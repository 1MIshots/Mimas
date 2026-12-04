"""Telegram Free: фоновая синхронизация ноды — только клиенты с истёкшей подпиской, учёт трафика."""

from __future__ import annotations

import asyncio
import json
import uuid as uuid_mod
from datetime import datetime, timezone
from typing import Any

from loguru import logger

import tgfree_rules as rules
from db_helpers import utc_now_iso
from web_admin.async_db import get_db_connection
from web_admin.core.tgfree import store
from web_admin.core.tgfree.client import NodeError, get_client, node_lock
from web_admin.core.tgfree.profile import build_node_config, client_inbounds, profile_hash, users_by_inbound


async def eligible_users(cfg: dict[str, str]) -> tuple[list[tuple[int, str]], dict[str, int]]:
    """Клиенты, которым сейчас положена нода: [(telegram_id, tgfree_uuid)] и счётчики для отчёта.

    Попутно: новый период (продление и повторное истечение) обнуляет израсходованное и ставит
    общий лимит; первому попаданию выдаётся отдельный UUID для ноды.
    """
    await store.ensure_columns()
    days = rules.parse_days(cfg.get(rules.SETTING_DAYS))
    global_limit = rules.parse_traffic_bytes(cfg.get(rules.SETTING_TRAFFIC_GB))
    now = datetime.now(timezone.utc)
    users: list[tuple[int, str]] = []
    stats = {'window': 0, 'over_limit': 0, 'reset': 0}
    async with get_db_connection() as db:
        async with db.execute('PRAGMA table_info(users)') as cur:
            cols = {row[1] for row in await cur.fetchall()}
        blocked = 'COALESCE(is_blocked, 0)' if 'is_blocked' in cols else '0'
        async with db.execute(
            f'SELECT telegram_id, REDACTED_CONFIG_VALUE_end_date, tgfree_uuid, tgfree_used_bytes, tgfree_limit_bytes, '
            f'tgfree_period FROM users WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL AND {blocked} = 0'
        ) as cur:
            rows = await cur.fetchall()
    new_uuids: list[tuple[str, int]] = []
    resets: list[tuple[int | None, str, int, str]] = []
    for tid, end_raw, user_uuid, used, limit, period in rows:
        if not rules.in_expired_window(rules.parse_end(end_raw), days, now):
            continue
        stats['window'] += 1
        if not user_uuid:
            user_uuid = str(uuid_mod.uuid4())
            new_uuids.append((user_uuid, tid))
        if not rules.same_period(period, end_raw):
            used, limit = 0, global_limit
            resets.append((global_limit, end_raw, tid, end_raw))
            stats['reset'] += 1
        if not rules.has_traffic_left(used, rules.effective_limit(limit, global_limit)):
            stats['over_limit'] += 1
            continue
        users.append((int(tid), str(user_uuid)))
    await _write_tx(
        ('UPDATE users SET tgfree_uuid = ? WHERE telegram_id = ? AND tgfree_uuid IS NULL', new_uuids),
        (
            'UPDATE users SET tgfree_used_bytes = 0, tgfree_limit_bytes = ?, tgfree_period = ? '
            'WHERE telegram_id = ? AND tgfree_period IS NOT ?',
            resets,
        ),
    )
    if new_uuids:
        ids = [tid for _, tid in new_uuids]
        async with get_db_connection() as db:
            async with db.execute(
                f'SELECT telegram_id, tgfree_uuid FROM users WHERE telegram_id IN ({",".join("?" * len(ids))})', ids
            ) as cur:
                actual = {int(t): str(u) for t, u in await cur.fetchall() if u}
        users = [(tid, actual.get(tid, u)) for tid, u in users]
    return users, stats


async def _write_tx(*statements: tuple[str, list[tuple]]) -> None:
    """Одна короткая транзакция записи. BEGIN IMMEDIATE берёт блокировку сразу (ожидание — busy_timeout),
    а внутри нет сетевых вызовов и чужих соединений."""
    statements = tuple((sql, rows) for sql, rows in statements if rows)
    if not statements:
        return
    async with get_db_connection() as db:
        await db.execute('BEGIN IMMEDIATE')
        try:
            for sql, rows in statements:
                await db.executemany(sql, rows)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


def _users_payload(profile: dict, users: list[tuple[int, str]]) -> list[dict[str, Any]]:
    return [
        {'inbound_tag': tag, 'users_data': [json.dumps(e, separators=(',', ':')) for e in entries]}
        for tag, entries in users_by_inbound(profile, users).items()
    ]


async def apply_profile(users: list[tuple[int, str]] | None = None, *, force: bool = False) -> dict[str, Any]:
    """ApplyConfig: профиль + текущие клиенты. Возвращает ответ ноды; состояние запоминается."""
    key = await store.get_node_key()
    profile = await store.get_profile()
    if not key:
        raise NodeError('Нода не подключена')
    if not client_inbounds(profile):
        raise NodeError('В профиле нет VLESS/Trojan-инбаундов с тегом')
    if (await store.get_state()).get('parked'):
        return {'success': True, 'message': 'Нода остановлена: профиль применится при запуске', 'report': {}}
    cfg = await store.read_settings()
    if users is None:
        users = (await eligible_users(cfg))[0] if cfg.get(rules.SETTING_ENABLED) == '1' else []
    payload = json.dumps(build_node_config(profile, users), ensure_ascii=False)
    async with node_lock(key):
        resp = await get_client(key).call('ApplyConfig', {'config': payload})
    report = resp.get('report') or {}
    if resp.get('success'):
        await store.update_state(
            profile_hash=profile_hash(profile), base_hash=report.get('base_hash') or '',
            users_count=len(users), applied_at=utc_now_iso(), last_error='',
        )
    else:
        await store.update_state(last_error=f"ApplyConfig: {resp.get('message') or report.get('result')}")
    return resp


async def sync_users(*, reason: str = 'tick') -> dict[str, Any]:
    """Сверка ноды с базой. Выключено — на ноде никого. Нода перезапустилась или профиль изменился — ApplyConfig."""
    cfg = await store.read_settings()
    key = await store.get_node_key()
    profile = await store.get_profile()
    state = await store.get_state()
    if not key or not client_inbounds(profile):
        return {'ok': False, 'skipped': 'нет ноды или профиля'}
    if state.get('parked'):
        return await _keep_parked(key, state)
    enabled = cfg.get(rules.SETTING_ENABLED) == '1'
    if enabled:
        users, counts = await eligible_users(cfg)
    else:
        users, counts = [], {}
        if not state.get('users_count'):
            return {'ok': True, 'skipped': 'выключено'}
    client = get_client(key)
    health = await client.call('Health')
    restarted = int(health.get('uptime') or 0) < int(state.get('node_uptime') or 0)
    need_apply = (
        health.get('status') != 'ok'
        or health.get('base_hash') != state.get('base_hash')
        or profile_hash(profile) != state.get('profile_hash')
    )
    result: dict[str, Any] = {'ok': True, 'users': len(users), **counts}
    if need_apply:
        resp = await apply_profile(users)
        result.update(applied=True, success=bool(resp.get('success')), message=resp.get('message') or '')
        result['ok'] = bool(resp.get('success'))
    else:
        async with node_lock(key):
            resp = await client.call('SyncUsers', {'inbounds': _users_payload(profile, users)})
        added = sum(len(r.get('added') or []) for r in resp.get('results') or [])
        removed = sum(len(r.get('removed') or []) for r in resp.get('results') or [])
        result.update(added=added, removed=removed, ok=bool(resp.get('success')), message=resp.get('message') or '')
        if added or removed:
            logger.info(f'[TGFREE] sync ({reason}): +{added} −{removed}, на ноде {len(users)}')
    if restarted or state.get('shaper_kbit') != desired_shaper_kbit(cfg):
        await reapply_shaper(silent=True)
    await store.update_state(
        node_uptime=int(health.get('uptime') or 0), node_version=health.get('version') or '',
        core_version=health.get('core_version') or '', users_count=len(users) if result['ok'] else state.get('users_count', 0),
        last_sync_at=utc_now_iso(), last_sync=result,
        last_error='' if result['ok'] else (result.get('message') or 'ошибка синхронизации'),
    )
    return result


PARK_CONFIG = {'log': {'loglevel': 'warning'}, 'inbounds': [], 'outbounds': [{'tag': 'direct', 'protocol': 'freedom'}]}


async def _apply_park(key) -> str:
    """Конфиг без инбаундов: порты клиентов закрыты, API ноды работает. Возвращает base_hash."""
    async with node_lock(key):
        resp = await get_client(key).call('ApplyConfig', {'config': json.dumps(PARK_CONFIG)})
    report = resp.get('report') or {}
    if not resp.get('success'):
        raise NodeError(f"Нода не приняла пустой конфиг: {resp.get('message') or report.get('result') or '?'}")
    return str(report.get('base_hash') or '')


async def _collect_quietly() -> None:
    try:
        await collect_stats()
    except Exception as e:
        logger.warning(f'[TGFREE] трафик перед остановкой: {e}')


async def _keep_parked(key, state: dict[str, Any]) -> dict[str, Any]:
    """После перезапуска нода поднимает конфиг установщика — возвращаем пустой."""
    health = await get_client(key).call('Health')
    result: dict[str, Any] = {'ok': True, 'parked': True}
    if health.get('base_hash') != state.get('parked_hash'):
        await _collect_quietly()
        parked_hash = await _apply_park(key)
        await store.update_state(parked_hash=parked_hash)
        result['reparked'] = True
        logger.info('[TGFREE] нода перезапускалась — снова остановлена')
    await store.update_state(
        node_uptime=int(health.get('uptime') or 0), node_version=health.get('version') or '',
        core_version=health.get('core_version') or '', last_sync_at=utc_now_iso(), last_sync=result, last_error='',
    )
    return result


async def stop_node() -> None:
    """Стоп: трафик снят, на ноде пустой конфиг; синхронизация держит её остановленной."""
    key = await store.get_node_key()
    if not key:
        raise NodeError('Нода не подключена')
    await _collect_quietly()
    parked_hash = await _apply_park(key)
    await store.update_state(
        parked=True, parked_hash=parked_hash, parked_at=utc_now_iso(), base_hash='', profile_hash='', users_count=0,
    )
    await _collect_quietly()
    logger.info('[TGFREE] нода остановлена')


async def start_node() -> dict[str, Any]:
    await store.update_state(parked=False, parked_hash='')
    resp = await apply_profile()
    if not resp.get('success'):
        raise NodeError(f"Нода не приняла профиль: {resp.get('message') or '?'}")
    logger.info('[TGFREE] нода запущена')
    return resp


async def restart_node() -> dict[str, Any]:
    """Перезапуск Xray: пустой конфиг и сразу профиль. Одинаковый конфиг нода не перезапускает."""
    key = await store.get_node_key()
    if not key:
        raise NodeError('Нода не подключена')
    if (await store.get_state()).get('parked'):
        raise NodeError('Нода остановлена — нажмите «Запустить»')
    await _collect_quietly()
    await _apply_park(key)
    resp = await apply_profile()
    if not resp.get('success'):
        raise NodeError(f"Xray остановлен, но профиль не применился: {resp.get('message') or '?'}. Синхронизация повторит")
    logger.info('[TGFREE] Xray перезапущен')
    return resp


_collect_lock = asyncio.Lock()


async def collect_stats() -> dict[str, Any]:
    """CollectStats с подтверждением: трафик пачки, общий итог ноды и id пачки пишутся в одной транзакции."""
    key = await store.get_node_key()
    if not key:
        return {'ok': False, 'skipped': 'нет ноды'}
    await store.ensure_columns()
    # Две параллельные выборки (тик и «Синхронизировать») не должны записать одну пачку дважды.
    async with _collect_lock:
        state = await store.get_state()
        acked = await store.get_ack_batch()
        client = get_client(key)
        legacy = bool(state.get('stats_legacy'))
        async with node_lock(key):
            if not legacy:
                try:
                    resp = await client.call('CollectStats', {'ack_batch': acked})
                except NodeError as e:
                    if e.code != 'UNIMPLEMENTED':
                        raise
                    legacy = True
                    await store.update_state(stats_legacy=True)
            if legacy:
                resp = await client.call('GetStats', {'reset': True, 'filter_type': 'user'})
                resp['batch'] = ''
        batch = resp.get('batch') or ''
        if not legacy and not batch:
            return {'ok': True, 'users': 0}
        if batch and batch == acked:
            return {'ok': True, 'users': 0, 'redelivered': True}
        per_user: dict[int, int] = {}
        total_up = total_down = 0
        for st in resp.get('stats') or []:
            if st.get('type') != 'user':
                continue
            up, down = int(st.get('upload') or 0), int(st.get('download') or 0)
            total_up += up
            total_down += down
            try:
                tid = int(st.get('tag'))
            except (TypeError, ValueError):
                continue
            per_user[tid] = per_user.get(tid, 0) + up + down
        rows = [(total, tid) for tid, total in per_user.items() if total > 0]
        traffic_rows = []
        if total_up or total_down:
            cfg = await store.read_settings()
            traffic_rows = [(store.SETTING_TRAFFIC, store.add_traffic(
                cfg.get(store.SETTING_TRAFFIC), total_up, total_down, datetime.now(timezone.utc),
            ))]
        await _write_tx(
            ('UPDATE users SET tgfree_used_bytes = COALESCE(tgfree_used_bytes, 0) + ? WHERE telegram_id = ?', rows),
            (store.UPSERT_SETTING, traffic_rows),
            (store.UPSERT_SETTING, [(store.SETTING_ACK, batch)] if batch else []),
        )
    over = await _anyone_over_limit(per_user)
    if over:
        await sync_users(reason='лимит трафика')
    return {'ok': True, 'users': len(per_user), 'bytes': sum(per_user.values()), 'over_limit': over}


async def _anyone_over_limit(per_user: dict[int, int]) -> int:
    if not per_user:
        return 0
    cfg = await store.read_settings()
    global_limit = rules.parse_traffic_bytes(cfg.get(rules.SETTING_TRAFFIC_GB))
    ids = list(per_user)
    marks = ','.join('?' * len(ids))
    async with get_db_connection() as db:
        async with db.execute(
            f'SELECT tgfree_used_bytes, tgfree_limit_bytes FROM users WHERE telegram_id IN ({marks})', ids
        ) as cur:
            rows = await cur.fetchall()
    return sum(1 for used, limit in rows if not rules.has_traffic_left(used, rules.effective_limit(limit, global_limit)))


def desired_shaper_kbit(cfg: dict[str, str]) -> int:
    try:
        mbit = max(0.0, float(str(cfg.get(store.SETTING_SPEED) or '0').replace(',', '.')))
    except ValueError:
        mbit = 0.0
    return int(mbit * 1000)


async def reapply_shaper(*, silent: bool = False) -> dict[str, Any] | None:
    """Скорость на IP из настроек (0 — ограничение снято). Применённое значение запоминается в состоянии,
    синхронизация повторяет SetShaper, пока нода его не примет."""
    key = await store.get_node_key()
    if not key:
        return None
    cfg = await store.read_settings()
    kbit = desired_shaper_kbit(cfg)
    payload: dict[str, Any] = {'enabled': kbit > 0, 'id': uuid_mod.uuid4().hex}
    if kbit:
        payload.update(ip_down_kbit=kbit, ip_up_kbit=kbit)
        fw = await store.get_json(store.SETTING_FIREWALL)
        if fw.get('panel_ips'):
            payload['exclude'] = fw['panel_ips']
    try:
        async with node_lock(key):
            resp = await get_client(key).call('SetShaper', payload)
    except NodeError as e:
        await store.update_state(shaper_kbit=None, shaper_error=str(e))
        if silent:
            logger.warning(f'[TGFREE] скорость не применена: {e}')
            return None
        raise
    state = str(resp.get('state') or '')
    if resp.get('supported') is False or state == 'error' or (kbit and state != 'active'):
        msg = resp.get('message') or ('ограничение скорости на ноде недоступно' if resp.get('supported') is False else f'состояние {state or "?"}')
        await store.update_state(shaper_kbit=None, shaper_error=msg)
        logger.warning(f'[TGFREE] скорость {kbit} кбит/с: нода ответила {msg}')
        if not silent:
            raise NodeError(f'Нода не включила ограничение скорости: {msg}')
        return resp
    await store.update_state(shaper_kbit=kbit, shaper_error='')
    logger.info(f'[TGFREE] скорость на IP: {kbit / 1000:g} Мбит/с ({state or "off"})')
    return resp


async def run_sync_tick() -> None:
    try:
        await sync_users()
    except NodeError as e:
        await store.update_state(last_error=str(e), last_sync_at=utc_now_iso())
        logger.warning(f'[TGFREE] синхронизация: {e}')
    except Exception as e:
        logger.error(f'[TGFREE] синхронизация: {type(e).__name__}: {e}')


async def run_stats_tick() -> None:
    try:
        await collect_stats()
    except NodeError as e:
        logger.warning(f'[TGFREE] трафик: {e}')
    except Exception as e:
        logger.error(f'[TGFREE] трафик: {type(e).__name__}: {e}')
