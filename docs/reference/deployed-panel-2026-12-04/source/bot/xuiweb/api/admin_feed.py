"""Данные для внешней админки: клиенты (GET /api/admin/clients) и их устройства
(GET /api/admin/devices).

Бот продаёт и подключает, админка (Remnawave Admin) контролирует: шаринг,
накрутку триалов, трафик. Панель ничего не знает об оплатах — их админка берёт
отсюда. Устройства тоже: подписку клиент получает через сабпейдж бота, и лимит
устройств бот считает по своему списку, а не по панели.

На каждого клиента: оплаты (подписка и гигабайты отдельно), текущий тариф,
сколько гигабайт докуплено, триал, покупает ли гигабайты, блокировка. Остаток
трафика админка считает сама по лимиту и расходу из панели. События (оплата,
блокировка, докупка) бот шлёт сразу, полный снимок админка забирает
постранично для сверки.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .client_info_fetch import _get_ro_connection
from .remnawave_panel import get_setting

MAX_LIMIT = 2000
DEVICES_MAX_LIMIT = 5000
_TRAFFIC_PAYMENT = 'traffic_renewal'
_DEVICES_PAYMENT = 'device_limit_upgrade'
_IN_CHUNK = 400


def _chunks(items: list, size: int = _IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _meta(raw_meta: Any) -> dict:
    try:
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else (raw_meta or {})
    except (TypeError, ValueError):
        meta = {}
    return meta if isinstance(meta, dict) else {}


def _payment_type(meta: dict) -> str:
    """Тип платежа из metadata_json; без типа — подписка."""
    return str(meta.get('payment_type') or 'REDACTED_CONFIG_VALUE')


def _as_gb(value: Any) -> float:
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def _csv_uuids(raw: Any) -> list[str]:
    return [s.strip().lower() for s in str(raw or '').split(',') if s.strip()]


async def _users_page(conn, offset: int, limit: int) -> list[dict[str, Any]]:
    async with conn.execute('PRAGMA table_info(users)') as cur:
        columns = {str(row[1]) for row in await cur.fetchall()}
    # is_blocked и reason_block бот добавляет при первой блокировке
    blocked = 'COALESCE(is_blocked, 0)' if 'is_blocked' in columns else '0'
    reason = 'reason_block' if 'reason_block' in columns else 'NULL AS reason_block'
    email = 'email' if 'email' in columns else 'NULL AS email'
    reg = 'registration_type' if 'registration_type' in columns else 'NULL AS registration_type'
    password = 'password_node' if 'password_node' in columns else 'NULL AS password_node'
    async with conn.execute(
        f"""
        SELECT telegram_id, username, real_username, {email}, {reg}, created_at,
               REDACTED_CONFIG_VALUE_end_date, {blocked}, {reason},
               COALESCE(is_trial_used, 0), limit_ip, xui_client_uuid,
               remnawave_short_uuid, remnawave_user_id, {password}
        FROM users ORDER BY telegram_id LIMIT ? OFFSET ?
        """,
        (limit, offset),
    ) as cur:
        rows = await cur.fetchall()
    out = []
    for r in rows:
        raw_password = r[14]
        out.append({
            'telegram_id': int(r[0]),
            'username': r[1],
            'real_username': r[2],
            'email': r[3],
            'registration_type': r[4] or 'telegram',
            'created_at': r[5],
            'REDACTED_CONFIG_VALUE_end': r[6],
            'is_blocked': bool(int(r[7] or 0)),
            'reason_block': r[8],
            'trial_used': bool(int(r[9] or 0)),
            'limit_ip': int(r[10]) if r[10] is not None else None,
            'sub_uuid': (str(r[11]).strip().lower() or None) if r[11] else None,
            'short_uuid': (str(r[12]).strip().lower() or None) if r[12] else None,
            'remnawave_user_id': int(r[13]) if r[13] is not None else None,
            'password_node': (str(raw_password).strip() if raw_password else None) or None,
        })
    return out


async def _payments(conn, telegram_ids: list[int]) -> dict[int, dict[str, Any]]:
    async with conn.execute('SELECT id, name, days, COALESCE(traffic_gb, 0) FROM tariffs') as cur:
        tariffs = {
            str(row[0]): {'id': int(row[0]), 'name': row[1], 'days': row[2], 'traffic_gb': int(row[3] or 0)}
            for row in await cur.fetchall()
        }
    stats: dict[int, dict[str, Any]] = {}
    for chunk in _chunks(telegram_ids):
        ph = ','.join('?' * len(chunk))
        async with conn.execute(
            f"""
            SELECT telegram_id, amount, currency, created_at, metadata_json
            FROM payments
            WHERE status = 'succeeded' AND telegram_id IN ({ph})
            ORDER BY created_at
            """,
            tuple(chunk),
        ) as cur:
            rows = await cur.fetchall()
        for tid, amount, currency, created_at, raw_meta in rows:
            s = stats.setdefault(int(tid), {
                'count': 0, 'sum_rub': 0.0, 'last_at': None,
                'REDACTED_CONFIG_VALUE_count': 0, 'traffic_count': 0, 'traffic_last_at': None,
                'devices_count': 0, 'traffic_gb_bought': 0.0, '_last_tariff': None,
            })
            meta = _meta(raw_meta)
            kind = _payment_type(meta)
            s['count'] += 1
            s['last_at'] = created_at
            if str(currency or 'RUB').upper() == 'RUB':
                s['sum_rub'] = round(s['sum_rub'] + float(amount or 0), 2)
            if kind == _TRAFFIC_PAYMENT:
                s['traffic_count'] += 1
                s['traffic_last_at'] = created_at
                s['traffic_gb_bought'] = round(s['traffic_gb_bought'] + _as_gb(meta.get('traffic_to_add_gb')), 2)
            elif kind == _DEVICES_PAYMENT:
                s['devices_count'] += 1
            else:
                s['REDACTED_CONFIG_VALUE_count'] += 1
                tariff_id = meta.get('tariff_id')
                s['_last_tariff'] = str(tariff_id) if tariff_id is not None else None
    for s in stats.values():
        tariff = tariffs.get(s.pop('_last_tariff') or '')
        s['tariff'] = tariff
        s['gb_tariff'] = bool(tariff and tariff['traffic_gb'] > 0)
    return stats


async def fetch_admin_clients(offset: int, limit: int) -> tuple[dict, int]:
    """Возвращает (тело JSON, HTTP-код)."""
    if offset < 0 or limit < 1 or limit > MAX_LIMIT:
        return {'ok': False, 'error': f'offset >= 0, limit 1..{MAX_LIMIT}'}, 400
    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503
    try:
        async with conn.execute('SELECT COUNT(*) FROM users') as cur:
            total = int((await cur.fetchone())[0] or 0)
        users = await _users_page(conn, offset, limit)
        payments = await _payments(conn, [u['telegram_id'] for u in users])
        exhausted = _csv_uuids(await get_setting(conn, 'remnawave_traffic_exhausted_squad_uuid'))
        trial_days_raw = await get_setting(conn, 'trial_days')
    except Exception as e:
        logging.error(f'[admin_feed] {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    empty_pay = {
        'count': 0, 'sum_rub': 0.0, 'last_at': None, 'REDACTED_CONFIG_VALUE_count': 0,
        'traffic_count': 0, 'traffic_last_at': None, 'devices_count': 0,
        'traffic_gb_bought': 0.0, 'tariff': None, 'gb_tariff': False,
    }
    for u in users:
        pay = payments.get(u['telegram_id']) or dict(empty_pay)
        u['payments'] = pay
        u['paid'] = pay['count'] > 0
        # Платит за гигабайты: докупал трафик или последняя подписка — тариф с ГБ
        u['buys_gb'] = pay['traffic_count'] > 0 or bool(pay['gb_tariff'])

    try:
        trial_days = max(0, int(float(trial_days_raw)))
    except (TypeError, ValueError):
        trial_days = None
    return {
        'ok': True,
        'total': total,
        'offset': offset,
        'limit': limit,
        'exhausted_squad_uuids': exhausted,
        'trial_days': trial_days,
        'clients': users,
    }, 200


async def _device_owners() -> dict[str, tuple]:
    """Клиент по любому uuid его подписки: (telegram_id, remnawave_short_uuid, remnawave_user_id).

    По ним админка находит юзера панели и для клиента, которого ещё нет в её снимке.
    """
    conn = await _get_ro_connection()
    if not conn:
        return {}
    owners: dict[str, tuple] = {}
    try:
        async with conn.execute(
            'SELECT telegram_id, xui_client_uuid, remnawave_short_uuid, remnawave_user_id FROM users'
        ) as cur:
            for tid, xui, short, panel_id in await cur.fetchall():
                short = str(short or '').strip().lower() or None
                owner = (
                    int(tid) if tid is not None else None,
                    short,
                    int(panel_id) if panel_id is not None else None,
                )
                for key in (str(xui or '').strip().lower(), short):
                    if key:
                        owners[key] = owner
    finally:
        await conn.close()
    return owners


async def fetch_admin_devices(after_id: int, limit: int) -> tuple[dict, int]:
    """Устройства с HWID из REDACTED_CONFIG_VALUE_access по возрастанию id. Возвращает (тело JSON, HTTP-код).

    Страницы — по id записи, а не OFFSET: устройства добавляются и во время
    прохода админки, и со сдвигом она пропускала бы чужие записи.
    """
    if after_id < 0 or limit < 1 or limit > DEVICES_MAX_LIMIT:
        return {'ok': False, 'error': f'after_id >= 0, limit 1..{DEVICES_MAX_LIMIT}'}, 400
    try:
        from devices.database import get_db_connection
    except ImportError:
        return {'ok': False, 'error': 'devices module not available'}, 503
    try:
        async with get_db_connection(read_only=True) as db:
            async with db.execute(
                """
                SELECT id, uuid, hwid, os, os_version, model, user_agent, created_at, access_time
                FROM REDACTED_CONFIG_VALUE_access
                WHERE id > ? AND hwid != '' AND hwid != '-'
                ORDER BY id LIMIT ?
                """,
                (after_id, limit),
            ) as cur:
                rows = await cur.fetchall()
        owners = await _device_owners() if rows else {}
    except Exception as e:
        logging.error(f'[admin_feed] devices: {e}')
        return {'ok': False, 'error': str(e)}, 500

    devices = []
    for r in rows:
        uuid = str(r[1] or '').strip().lower()
        telegram_id, short_uuid, panel_id = owners.get(uuid) or (None, None, None)
        devices.append({
            'id': int(r[0]),
            'uuid': uuid,
            'hwid': r[2],
            'os': r[3] or None,
            'os_version': r[4] or None,
            'model': r[5] or None,
            'user_agent': r[6] or None,
            'created_at': r[7],
            'access_time': r[8],
            'telegram_id': telegram_id,
            'short_uuid': short_uuid,
            'remnawave_user_id': panel_id,
        })
    return {
        'ok': True,
        'after_id': after_id,
        'limit': limit,
        # null — страница последняя
        'next_after_id': devices[-1]['id'] if len(devices) == limit else None,
        'devices': devices,
    }, 200
