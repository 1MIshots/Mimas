"""Индекс доменов Cloudflare и Timeweb DNS в памяти: IP → привязанные домены.

Раз в 5 минут собирает A/AAAA-записи всех зон и поддоменов. Хранение только
в RAM. Нужен редактору хостов: ввели IP в адрес — подсказываем домены для
SNI и Host.

Включается настройкой dns_index_enabled ('1' по умолчанию). Без токенов
API_CF_DNS / API_TW_DNS в .env задача не запускается.
"""
from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import Any, Dict, List, Optional

from loguru import logger

from app_config import app_conf
from db_helpers import utc_now_iso

SETTING_ENABLED = 'dns_index_enabled'
JOB_ID = 'dns_index_refresh'
INTERVAL_MIN = 5
_RECORD_TYPES = frozenset({'A', 'AAAA'})
_TW_CONCURRENCY = 4

_by_ip: Dict[str, List[Dict[str, Any]]] = {}
_state: Dict[str, Any] = {'updated_at': None, 'updated_ts': 0.0, 'error': None, 'records': 0, 'running': False}
_lock: Optional[asyncio.Lock] = None
_scheduler_ref: Any = None


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _norm_ip(raw: Any) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(str(raw or '').strip()))
    except ValueError:
        return None


def _norm_name(raw: Any) -> str:
    return str(raw or '').strip().rstrip('.').lower()


def providers() -> Dict[str, bool]:
    from web_admin.core.cloudflare_dns import cf_token
    from web_admin.core.timeweb_dns import tw_token

    return {'cloudflare': bool(cf_token()), 'timeweb': bool(tw_token())}


def has_credentials() -> bool:
    return any(providers().values())


async def is_enabled() -> bool:
    await app_conf.load_settings()
    return str(app_conf.get(SETTING_ENABLED, '1')).strip() == '1'


async def _collect_cloudflare(out: List[dict], errors: List[str]) -> None:
    from web_admin.core.cloudflare_dns import list_all

    zones, err, _ = await list_all('/zones')
    if err:
        errors.append(f'Cloudflare: {err}')
        return
    for zone in zones:
        if not isinstance(zone, dict) or not zone.get('id'):
            continue
        records, rerr, _ = await list_all(f"/zones/{zone['id']}/dns_records")
        if rerr:
            errors.append(f"Cloudflare {zone.get('name')}: {rerr}")
            continue
        for rec in records:
            if not isinstance(rec, dict) or str(rec.get('type') or '').upper() not in _RECORD_TYPES:
                continue
            out.append({
                'ip': rec.get('content'),
                'name': rec.get('name'),
                'provider': 'cloudflare',
                'zone': zone.get('name') or '',
                'proxied': bool(rec.get('proxied')),
            })


async def _collect_timeweb(out: List[dict], errors: List[str]) -> None:
    from web_admin.core.timeweb_dns import _enc_fqdn, list_paged, tw_request

    domains, err, _ = await list_paged('/domains', 'domains')
    if err:
        errors.append(f'Timeweb: {err}')
        return
    hosts: List[tuple] = []
    for d in domains:
        if not isinstance(d, dict):
            continue
        zone = _norm_name(d.get('fqdn'))
        if not zone:
            continue
        hosts.append((zone, zone))
        subs = d.get('subdomains')
        if not isinstance(subs, list):
            payload, perr, _ = await tw_request('GET', f'/domains/{_enc_fqdn(zone)}')
            dom = payload.get('domain') if isinstance(payload, dict) and isinstance(payload.get('domain'), dict) else payload
            subs = dom.get('subdomains') if not perr and isinstance(dom, dict) else []
        for sub in subs or []:
            sf = _norm_name(sub.get('fqdn')) if isinstance(sub, dict) else ''
            if sf and (zone, sf) not in hosts:
                hosts.append((zone, sf))

    sem = asyncio.Semaphore(_TW_CONCURRENCY)

    async def one(zone: str, host: str) -> None:
        async with sem:
            recs, rerr, _ = await list_paged(f'/domains/{_enc_fqdn(host)}/dns-records', 'dns_records')
        if rerr:
            if host == zone:
                errors.append(f'Timeweb {zone}: {rerr}')
            return
        for rec in recs:
            if not isinstance(rec, dict) or str(rec.get('type') or '').upper() not in _RECORD_TYPES:
                continue
            data = rec.get('data') if isinstance(rec.get('data'), dict) else {}
            sub = _norm_name(data.get('subdomain') or rec.get('subdomain'))
            if not sub:
                name = host
            elif sub.endswith('.' + zone) or sub == zone:
                name = sub
            else:
                name = f'{sub}.{host}'
            out.append({
                'ip': data.get('value') or rec.get('value'),
                'name': name,
                'provider': 'timeweb',
                'zone': zone,
                'proxied': False,
            })

    await asyncio.gather(*(one(z, h) for z, h in hosts))


async def refresh(force: bool = False) -> Dict[str, Any]:
    """Пересобрать индекс. Параллельные вызовы ждут уже идущий."""
    lock = _get_lock()
    if lock.locked() and not force:
        async with lock:
            return status()
    async with lock:
        avail = providers()
        if not any(avail.values()):
            _state.update(error='Нет токенов API_CF_DNS / API_TW_DNS в .env')
            return status()
        _state['running'] = True
        rows: List[dict] = []
        errors: List[str] = []
        try:
            tasks = []
            if avail['cloudflare']:
                tasks.append(_collect_cloudflare(rows, errors))
            if avail['timeweb']:
                tasks.append(_collect_timeweb(rows, errors))
            await asyncio.gather(*tasks)
        except Exception as e:
            errors.append(f'{type(e).__name__}: {e}')
        finally:
            _state['running'] = False

        by_ip: Dict[str, List[Dict[str, Any]]] = {}
        seen = set()
        for row in rows:
            ip = _norm_ip(row.get('ip'))
            name = _norm_name(row.get('name'))
            if not ip or not name or (ip, name) in seen:
                continue
            seen.add((ip, name))
            by_ip.setdefault(ip, []).append({
                'name': name, 'provider': row['provider'], 'zone': row['zone'], 'proxied': row['proxied'],
            })
        for items in by_ip.values():
            items.sort(key=lambda x: (x['name'].count('.'), x['name']))

        # Ошибка одного провайдера не стирает рабочий индекс целиком
        if by_ip or not _by_ip:
            _by_ip.clear()
            _by_ip.update(by_ip)
            _state.update(updated_at=utc_now_iso(), updated_ts=time.time(), records=len(seen))
        _state['error'] = '; '.join(errors) if errors else None
        if errors:
            logger.warning(f'[DNS-INDEX] {_state["error"]}')
        logger.info(f'[DNS-INDEX] IP: {len(_by_ip)}, записей: {_state["records"]}')
        return status()


def status() -> Dict[str, Any]:
    return {
        'updated_at': _state['updated_at'],
        'error': _state['error'],
        'records': _state['records'],
        'ips': len(_by_ip),
        'running': bool(_state['running']),
    }


def snapshot() -> Dict[str, List[Dict[str, Any]]]:
    return {ip: [dict(x) for x in items] for ip, items in _by_ip.items()}


def lookup(ip: str) -> List[Dict[str, Any]]:
    key = _norm_ip(ip)
    return [dict(x) for x in _by_ip.get(key, [])] if key else []


async def run_tick() -> None:
    if not await is_enabled() or not has_credentials():
        return
    try:
        await refresh()
    except Exception as e:
        logger.warning(f'[DNS-INDEX] tick: {type(e).__name__}: {e}')


def bind_scheduler(scheduler: Any) -> None:
    global _scheduler_ref
    _scheduler_ref = scheduler


async def sync_scheduler(scheduler: Any = None) -> None:
    """Включить/выключить задачу по настройке и наличию токенов."""
    scheduler = scheduler or _scheduler_ref
    if scheduler is None:
        return
    from datetime import datetime, timedelta

    enabled = await is_enabled() and has_credentials()
    job = scheduler.get_job(JOB_ID)
    if not enabled:
        if job is not None:
            scheduler.pause_job(JOB_ID)
        if not await is_enabled():
            _by_ip.clear()
            _state.update(updated_at=None, updated_ts=0.0, records=0, error=None)
        logger.info('[DNS-INDEX] задача выключена' + ('' if has_credentials() else ': нет токенов DNS'))
        return
    if job is None:
        scheduler.add_job(
            run_tick, 'interval', minutes=INTERVAL_MIN, id=JOB_ID, replace_existing=True,
            max_instances=1, coalesce=True, next_run_time=datetime.now() + timedelta(seconds=15),
        )
    else:
        scheduler.resume_job(JOB_ID)
        if not _state['updated_ts']:
            scheduler.modify_job(JOB_ID, next_run_time=datetime.now() + timedelta(seconds=5))
    logger.info(f'[DNS-INDEX] задача включена, раз в {INTERVAL_MIN} мин')
