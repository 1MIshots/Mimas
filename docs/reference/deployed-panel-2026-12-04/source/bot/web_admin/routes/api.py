from quart import Blueprint, jsonify, request, session, current_app
import asyncio
import ipaddress
import json
import math
import os
import re
import sys
import time
import traceback
import aiofiles
import httpx
from datetime import datetime, timezone, timedelta

from loguru import logger
from config import DATABASE_NAME as ROOT_DB_PATH
from app_config import app_conf
from tg_sender import send_telegram_message
from remnawave.models import UpdateUserBodyDto
from remnawave_manager import remnawave_manager_instance, normalize_remnawave_node_uuid
from web_admin.async_db import async_query_db, async_execute_db, get_table_columns_cached
from web_admin.core.user_limit import update_user_device_limit
from web_admin.core.dates import subscription_end_to_utc_iso
from web_admin.core.admin_action_log import log_admin_action
from web_admin.core.user_delete import purge_user_record
from subscription_manager import grant_subscription
# get_devices_by_uuid / get_latest_access_by_uuid импортируются локально в api_user_security (fallback)


def _host_is_ip(host: str) -> bool:
    if not host or ':' in host:
        host = host.split(':')[0] if host else ''
    return bool(re.match(r'^\d+\.\d+\.\d+\.\d+$', host))


api_bp = Blueprint('api', __name__)
@api_bp.before_request
async def _api_require_login():
    try:
        if _host_is_ip(request.host or ''):
            return jsonify({'error': 'forbidden', 'message': 'Access by IP is not allowed'}), 403
        # IP-whitelist (см. web_admin/core/ip_whitelist.py).
        # На уровне API возвращаем 404, чтобы не палить наличие админки.
        try:
            from web_admin.core.ip_whitelist import (
                get_whitelist_state, resolve_client_ip,
                is_ip_allowed, is_loopback,
            )
            wl_enabled, wl_networks, _ = await get_whitelist_state()
            if wl_enabled:
                client_ip = resolve_client_ip(request)
                if not is_loopback(client_ip) and not is_ip_allowed(client_ip, wl_networks):
                    return '', 404
        except Exception:
            # Любая ошибка whitelist-логики не должна валить /api/.
            pass
        if not session.get('admin_user_id'):
            return jsonify({'error': 'unauthorized'}), 401
    except Exception:
        return jsonify({'error': 'unauthorized'}), 401



def _get_database_path() -> str:
    # Абсолютный путь к БД из корня проекта
    return ROOT_DB_PATH


async def _load_servers_from_settings_async() -> list:
    try:
        row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        return json.loads(row['value']) if row and row.get('value') else []
    except Exception:
        return []


# Кэш последних значений трафика по серверам для вычисления скоростей (netIO) по дельте
_NET_TRAFFIC_CACHE: dict[int, dict] = {}

async def _get_setting_value_async(key: str) -> str | None:
    row = await async_query_db("SELECT value FROM settings WHERE key = ?", (key,), one=True)
    return row['value'] if row and row.get('value') else None


_COOP_INDEXES_READY = False


async def _ensure_cooperation_indexes() -> None:
    """aaaa"""
    global _COOP_INDEXES_READY
    if _COOP_INDEXES_READY:
        return
    statements = (
        "CREATE INDEX IF NOT EXISTS idx_users_invited_by ON users(invited_by)",
        "CREATE INDEX IF NOT EXISTS idx_users_invited_by_method ON users(invited_by, invited_by_method)",
        "CREATE INDEX IF NOT EXISTS idx_payments_telegram_status ON payments(telegram_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_partner_accruals_partner_payer ON partner_accruals(partner_id, payer_id)",
        "CREATE INDEX IF NOT EXISTS idx_referral_payment_bonus_ref ON referral_payment_bonus(ref_user_id, invited_user_id, bonus_type)",
    )
    for sql in statements:
        try:
            await async_execute_db(sql, ())
        except Exception as exc:
            logger.warning(f"[API] cooperation index failed: {exc}")
    _COOP_INDEXES_READY = True


def _empty_cooperation_stats() -> dict:
    return {
        'regular': {
            'count': 0,
            'payers_count': 0,
            'payments_count': 0,
            'sum_by_currency': {},
            'bonus_join_count': 0,
            'bonus_first_payment_count': 0,
        },
        'partners': {
            'count': 0,
            'payers_count': 0,
            'payments_count': 0,
            'sum_by_currency': {},
            'total_bonus_rub': 0.0,
        },
    }


async def _cooperation_stats(telegram_id: int) -> dict:
    """Сводка по приглашённым без выгрузки всего списка (агрегаты SQL)."""
    await _ensure_cooperation_indexes()
    stats = _empty_cooperation_stats()
    try:
        count_rows = await async_query_db(
            """
            SELECT CASE WHEN COALESCE(invited_by_method, '') = 'partner' THEN 'partner' ELSE 'regular' END AS kind,
                   COUNT(*) AS c
            FROM users
            WHERE invited_by = ?
            GROUP BY kind
            """,
            (telegram_id,),
        )
        for row in count_rows or []:
            key = 'partners' if row['kind'] == 'partner' else 'regular'
            stats[key]['count'] = int(row['c'] or 0)
    except Exception as exc:
        logger.warning(f"[API] cooperation counts failed: {exc}")

    try:
        pay_rows = await async_query_db(
            """
            SELECT CASE WHEN COALESCE(u.invited_by_method, '') = 'partner' THEN 'partner' ELSE 'regular' END AS kind,
                   COALESCE(NULLIF(p.currency, ''), 'RUB') AS cur,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(p.amount), 0) AS s
            FROM users u
            INNER JOIN payments p ON p.telegram_id = u.telegram_id AND p.status = 'succeeded'
            WHERE u.invited_by = ?
            GROUP BY kind, cur
            """,
            (telegram_id,),
        )
        for row in pay_rows or []:
            bucket = stats['partners'] if row['kind'] == 'partner' else stats['regular']
            bucket['payments_count'] += int(row['cnt'] or 0)
            cur = row['cur'] or 'RUB'
            bucket['sum_by_currency'][cur] = bucket['sum_by_currency'].get(cur, 0) + float(row['s'] or 0)
    except Exception as exc:
        logger.warning(f"[API] cooperation payments aggregate failed: {exc}")

    try:
        payer_rows = await async_query_db(
            """
            SELECT CASE WHEN COALESCE(u.invited_by_method, '') = 'partner' THEN 'partner' ELSE 'regular' END AS kind,
                   COUNT(DISTINCT p.telegram_id) AS payers
            FROM users u
            INNER JOIN payments p ON p.telegram_id = u.telegram_id AND p.status = 'succeeded'
            WHERE u.invited_by = ?
            GROUP BY kind
            """,
            (telegram_id,),
        )
        for row in payer_rows or []:
            key = 'partners' if row['kind'] == 'partner' else 'regular'
            stats[key]['payers_count'] = int(row['payers'] or 0)
    except Exception as exc:
        logger.warning(f"[API] cooperation payers aggregate failed: {exc}")

    try:
        bonus_rows = await async_query_db(
            """
            SELECT bonus_type, COUNT(*) AS c
            FROM referral_payment_bonus
            WHERE ref_user_id = ? AND bonus_type IN ('join', 'payment')
            GROUP BY bonus_type
            """,
            (telegram_id,),
        )
        for row in bonus_rows or []:
            if row['bonus_type'] == 'join':
                stats['regular']['bonus_join_count'] = int(row['c'] or 0)
            elif row['bonus_type'] == 'payment':
                stats['regular']['bonus_first_payment_count'] = int(row['c'] or 0)
    except Exception as exc:
        logger.warning(f"[API] cooperation referral bonuses failed: {exc}")

    try:
        bonus_total = await async_query_db(
            """
            SELECT COALESCE(SUM(bonus), 0) AS total
            FROM partner_accruals
            WHERE partner_id = ? AND payer_id IS NOT NULL
            """,
            (telegram_id,),
            one=True,
        )
        if bonus_total:
            stats['partners']['total_bonus_rub'] = float(bonus_total['total'] or 0)
    except Exception as exc:
        logger.warning(f"[API] cooperation partner bonus failed: {exc}")

    return stats


async def _enrich_cooperation_page(owner_id: int, rows: list, is_partner: bool) -> list[dict]:
    items = [dict(r) for r in rows]
    if not items:
        return []
    ids = [int(r['telegram_id']) for r in items]
    placeholders = ','.join('?' * len(ids))
    pay_map: dict[int, dict] = {}
    try:
        pay_rows = await async_query_db(
            f"""
            SELECT telegram_id,
                   COALESCE(NULLIF(currency, ''), 'RUB') AS cur,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(amount), 0) AS s
            FROM payments
            WHERE status = 'succeeded' AND telegram_id IN ({placeholders})
            GROUP BY telegram_id, cur
            """,
            tuple(ids),
        )
        for row in pay_rows or []:
            rid = int(row['telegram_id'])
            bucket = pay_map.setdefault(rid, {'count': 0, 'sum_by_cur': {}})
            bucket['count'] += int(row['cnt'] or 0)
            cur = row['cur'] or 'RUB'
            bucket['sum_by_cur'][cur] = bucket['sum_by_cur'].get(cur, 0) + float(row['s'] or 0)
    except Exception as exc:
        logger.warning(f"[API] cooperation page payments failed: {exc}")

    bonus_map: dict[int, dict] = {}
    if is_partner:
        try:
            bonus_rows = await async_query_db(
                f"""
                SELECT payer_id, COALESCE(SUM(bonus), 0) AS total
                FROM partner_accruals
                WHERE partner_id = ? AND payer_id IN ({placeholders})
                GROUP BY payer_id
                """,
                (owner_id, *ids),
            )
            for row in bonus_rows or []:
                bonus_map[int(row['payer_id'])] = {'total': float(row['total'] or 0)}
        except Exception as exc:
            logger.warning(f"[API] cooperation page partner bonus failed: {exc}")
    else:
        try:
            bonus_rows = await async_query_db(
                f"""
                SELECT invited_user_id, bonus_type
                FROM referral_payment_bonus
                WHERE ref_user_id = ? AND invited_user_id IN ({placeholders})
                  AND bonus_type IN ('join', 'payment')
                """,
                (owner_id, *ids),
            )
            for row in bonus_rows or []:
                flags = bonus_map.setdefault(int(row['invited_user_id']), {'join': False, 'payment': False})
                if row['bonus_type'] == 'join':
                    flags['join'] = True
                elif row['bonus_type'] == 'payment':
                    flags['payment'] = True
        except Exception as exc:
            logger.warning(f"[API] cooperation page referral bonus failed: {exc}")

    for item in items:
        rid = int(item['telegram_id'])
        stats = pay_map.get(rid, {'count': 0, 'sum_by_cur': {}})
        item['payments_count'] = stats['count']
        item['payments_sum_by_currency'] = dict(stats['sum_by_cur'])
        if is_partner:
            item['invitation_bonus'] = 0
            item['first_payment_bonus'] = 0
            item['total_bonus'] = bonus_map.get(rid, {}).get('total', 0.0)
            item['has_invitation_bonus_days'] = False
            item['has_first_payment_bonus_days'] = False
        else:
            flags = bonus_map.get(rid, {'join': False, 'payment': False})
            item['invitation_bonus'] = 0
            item['first_payment_bonus'] = 0
            item['total_bonus'] = 0
            item['has_invitation_bonus_days'] = bool(flags.get('join'))
            item['has_first_payment_bonus_days'] = bool(flags.get('payment'))
    return items

@api_bp.route('/ip_lookup')
async def api_ip_lookup():
    from web_admin.core.geoip_mmdb import is_mmdb_available
    from web_admin.core.ip_geo_lookup import lookup_ip_info_for_api

    ip = (request.args.get('ip') or '').strip()
    if not ip:
        return jsonify({'ok': False, 'error': 'missing_ip'}), 400
    try:
        ipaddress.ip_address(ip)
    except Exception:
        return jsonify({'ok': False, 'error': 'invalid_ip'}), 400
    if not is_mmdb_available():
        return jsonify({'ok': True, 'ip': ip, 'info': None, 'no_mmdb': True})
    try:
        data = await lookup_ip_info_for_api(ip)
        return jsonify({'ok': True, 'ip': ip, 'info': data})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/ipwho')
async def api_ipwho_lookup():
    """Hover-карточка IP: ipwho.is, для частных адресов — только классификация."""
    from web_admin.core.ipwho_lookup import lookup_ipwho

    ip = (request.args.get('ip') or '').strip()
    if not ip:
        return jsonify({'ok': False, 'error': 'missing_ip'}), 400
    try:
        ipaddress.ip_address(ip)
    except Exception:
        return jsonify({'ok': False, 'error': 'invalid_ip'}), 400
    try:
        data = await lookup_ipwho(ip)
        return jsonify(data)
    except Exception as e:
        return jsonify({'ok': False, 'ip': ip, 'error': str(e)}), 500


@api_bp.route('/project_ips')
async def api_project_ips():
    """IP нод, хостов и профилей из памяти (агрегация при старте и раз в час)."""
    if session.get('admin_role') != 'admin':
        return jsonify({'ok': False, 'error': 'forbidden'}), 403
    from web_admin.core.project_ips import snapshot_project_ips

    return jsonify(snapshot_project_ips())


async def _fetch_server_statuses(servers: list, timeout: int = 10) -> list:
    return []



@api_bp.route('/server_statuses')
async def api_server_statuses():
    servers_list = await _load_servers_from_settings_async()
    try:
        statuses = await _fetch_server_statuses(servers_list, timeout=10)
        return jsonify({'servers': statuses})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@api_bp.route('/online_clients_total')
async def api_online_clients_total():
    """Возвращает общее количество онлайн клиентов по всем доступным сервисам (3X-UI и Remnawave)"""
    try:
        total_online = 0
        xui_online = 0
        remnawave_online = 0
        xui_available = False
        remnawave_available = False
        
        # 3X-UI удалён — онлайн только Remnawave.
        xui_online = 0
        xui_available = False
        
        # Получаем онлайн клиентов с Remnawave (только если включен)
        try:
            remnawave_enabled = app_conf.get('remnawave_enabled', False)
            
            if remnawave_enabled:
                system_stats = await remnawave_manager_instance.get_system_stats()
                if system_stats and 'online_stats' in system_stats:
                    remnawave_online = system_stats['online_stats'].get('online_now', 0) or 0
                    remnawave_available = True
        except Exception as e:
            current_app.logger.warning(f"Ошибка получения онлайн клиентов Remnawave: {e}")
        
        # Суммируем только если сервисы доступны
        if xui_available:
            total_online += xui_online
        if remnawave_available:
            total_online += remnawave_online
        
        return jsonify({
            'ok': True,
            'total_online': total_online,
            'xui_online': xui_online if xui_available else None,
            'remnawave_online': remnawave_online if remnawave_available else None,
            'xui_available': xui_available,
            'remnawave_available': remnawave_available
        })
    except Exception as e:
        current_app.logger.error(f"Ошибка получения общего количества онлайн клиентов: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


# --- Новый endpoint: статус одного сервера (для быстрого инкрементального обновления карточек) ---
async def _fetch_one_server_status(server_conf: dict, timeout: int = 10) -> dict:
    return {
        'id': server_conf.get('id'),
        'name': server_conf.get('name'),
        'status': False,
        'timeout': False,
        'error': '3X-UI removed',
        'ping_ms': None,
        'stats': {},
    }



@api_bp.route('/server_status/<int:server_id>')
async def api_server_status(server_id: int):
    try:
        timeout = int((request.args.get('timeout') or 10))
    except Exception:
        timeout = 10
    servers = await _load_servers_from_settings_async()
    server = next((s for s in servers if s.get('id') == server_id), None)
    if not server:
        return jsonify({'error': 'server_not_found'}), 404
    try:
        # Специальная обработка виртуального сервера-балансировщика
        if server.get('type') == 'balancer':
            try:
                member_ids = [int(x) for x in (server.get('members') or []) if isinstance(x, (int, str))]
            except Exception:
                member_ids = []
            # Также учитываем якорный сервер
            try:
                parent_id = int(server.get('parent_id') or 0)
            except Exception:
                parent_id = 0
            ids = list({*[m for m in member_ids if isinstance(m, int) and m > 0], *( [parent_id] if parent_id else [] )})
            members = [s for s in servers if s.get('id') in ids]
            # Параллельно собираем статусы участников (короткий таймаут)
            async def _gather_members(arr: list[dict]):
                tasks = [_fetch_one_server_status(cfg, timeout=min(timeout, 8)) for cfg in arr]
                return await asyncio.gather(*tasks, return_exceptions=False)
            try:
                results = await _gather_members(members) if members else []
            except Exception:
                results = []
            any_ok = any(r.get('status') for r in results)
            # Агрегированные метрики
            total_online = sum(int(r.get('stats', {}).get('online_users') or 0) for r in results)
            # Убрано: active_users - загрузка всего inbound с 40k клиентов слишком медленная
            # total_clients = sum(int(r.get('stats', {}).get('active_users') or 0) for r in results)
            # Вычисляем средний пинг среди работающих серверов
            working_pings = [r.get('ping_ms') for r in results if r.get('status') and r.get('ping_ms') is not None]
            avg_ping_ms = round(sum(working_pings) / len(working_pings), 0) if working_pings else None
            # Формируем ответ
            agg = {
                'id': server_id,
                'name': server.get('name'),
                'status': any_ok,
                'timeout': False,
                'ping_ms': avg_ping_ms,
                'error': None if any_ok else 'no members up',
                'stats': {
                    'online_users': total_online,
                    # 'active_users': total_clients,  # Убрано
                    'members': [{ 'id': r.get('id'), 'name': r.get('name'), 'status': r.get('status') } for r in results]
                }
            }
            return jsonify(agg)
        # Обычный сервер
        result = await _fetch_one_server_status(server, timeout=timeout)
        return jsonify(result)
    except Exception as e:
        return jsonify({'id': server_id, 'status': False, 'timeout': False, 'error': str(e), 'ping_ms': None, 'stats': {}}), 200


@api_bp.route('/all_user_ids')
async def api_all_user_ids():
    # Проверяем наличие колонки is_blocked
    column_names = await get_table_columns_cached('users')
    has_is_blocked = 'is_blocked' in column_names
    if has_is_blocked:
        rows = await async_query_db("SELECT telegram_id FROM users WHERE COALESCE(is_blocked, 0) = 0")
    else:
        rows = await async_query_db("SELECT telegram_id FROM users")
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})


# --- Nginx access log tail (/var/log/nginx/access.log) ---
async def _tail_lines_async(filepath: str, max_lines: int = 200, max_bytes: int = 400_000) -> list[str]:
    try:
        size = os.path.getsize(filepath)  # os.path.getsize быстрый, можно оставить
        async with aiofiles.open(filepath, 'rb') as f:
            if size > max_bytes:
                await f.seek(-max_bytes, os.SEEK_END)
            data = await f.read()
        try:
            text = data.decode('utf-8', errors='ignore')
        except Exception:
            text = data.decode('latin-1', errors='ignore')
        lines = text.strip().splitlines()
        return lines[-max_lines:]
    except Exception:
        return []
## Removed temporary API for SBP-only toggle; now handled via settings form

@api_bp.route('/expired_user_ids')
async def api_expired_user_ids():
    column_names = await get_table_columns_cached('users')
    has_is_blocked = 'is_blocked' in column_names
    # Истекшие: есть дата окончания и она <= сейчас (используем UTC время)
    now_utc_str = datetime.now(timezone.utc).isoformat()
    if has_is_blocked:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL "
            "AND REDACTED_CONFIG_VALUE_end_date <= ? "
            "AND COALESCE(is_blocked, 0) = 0"
        )
    else:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL "
            "AND REDACTED_CONFIG_VALUE_end_date <= ?"
        )
    rows = await async_query_db(q, (now_utc_str,))
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})

@api_bp.route('/expired_no_trial_user_ids')
async def api_expired_no_trial_user_ids():
    column_names = await get_table_columns_cached('users')
    has_is_blocked = 'is_blocked' in column_names
    # Истекшие без использованного доп. триала: REDACTED_CONFIG_VALUE_end_date <= now И free_renewal_used = 0 (или NULL)
    now_utc_str = datetime.now(timezone.utc).isoformat()
    if has_is_blocked:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL "
            "AND REDACTED_CONFIG_VALUE_end_date <= ? "
            "AND COALESCE(free_renewal_used, 0) = 0 "
            "AND COALESCE(is_blocked, 0) = 0"
        )
    else:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL "
            "AND REDACTED_CONFIG_VALUE_end_date <= ? "
            "AND COALESCE(free_renewal_used, 0) = 0"
        )
    rows = await async_query_db(q, (now_utc_str,))
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})

@api_bp.route('/active_user_ids')
async def api_active_user_ids():
    column_names = await get_table_columns_cached('users')
    has_is_blocked = 'is_blocked' in column_names
    # Активные: подписка действует в данный момент (REDACTED_CONFIG_VALUE_end_date > now_utc)
    now_utc_str = datetime.now(timezone.utc).isoformat()
    if has_is_blocked:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL "
            "AND REDACTED_CONFIG_VALUE_end_date > ? "
            "AND COALESCE(is_blocked, 0) = 0"
        )
    else:
        q = (
            "SELECT telegram_id FROM users "
            "WHERE REDACTED_CONFIG_VALUE_end_date IS NOT NULL "
            "AND REDACTED_CONFIG_VALUE_end_date > ?"
        )
    rows = await async_query_db(q, (now_utc_str,))
    return jsonify({"user_ids": [r['telegram_id'] for r in rows]})

@api_bp.route('/check_active_registrations')
async def api_check_active_registrations():
    """Проверяет, есть ли пользователи без UUID, созданные в последние 2 минуты
    (т.е. потенциально находящиеся в процессе регистрации). Блокировать удаление
    нужно только если такие реально есть, а не любые регистрации за окно."""

    try:
        time_window_minutes = 2
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=time_window_minutes)).isoformat()

        column_names = await get_table_columns_cached('users')
        has_is_blocked = 'is_blocked' in column_names

        # Считаем только тех, кто без UUID и зарегистрирован недавно — именно они
        # могут "прямо сейчас" дойти до получения UUID и попасть под удаление.
        if has_is_blocked:
            q = (
                "SELECT COUNT(*) as count FROM users "
                "WHERE created_at >= ? "
                "AND (uuid IS NULL OR uuid = '') "
                "AND COALESCE(is_blocked, 0) = 0"
            )
        else:
            q = (
                "SELECT COUNT(*) as count FROM users "
                "WHERE created_at >= ? "
                "AND (uuid IS NULL OR uuid = '')"
            )

        result = await async_query_db(q, (cutoff,), one=True)
        count = result['count'] if result else 0

        return jsonify({
            "has_active_registrations": count > 0,
            "registrations_count": count,
            "time_window_minutes": time_window_minutes
        })
    except Exception as e:
        current_app.logger.error(f"Ошибка проверки активных регистраций: {e}")
        # При ошибке — оставляем строгий режим (блок), но это легко увидеть в UI.
        return jsonify({
            "has_active_registrations": True,
            "error": str(e)
        }), 500

# ⚠️ ОПАСНЫЕ ОПЕРАЦИИ
# Эндпоинт безвозвратно удаляет из users записи с пустым xui_client_uuid.
# Есть встроенные предохранители: отмена при регистрациях за последние 5 минут
# и пропуск пользователей со связанными данными (платежи, промокоды, ошибки
# восстановления, партнёрские начисления). Тем не менее операция необратима —
# при изменениях сохранять эти проверки и ограничение по роли (только админ).
@api_bp.route('/delete_empty_uuid_users', methods=['POST'])
async def api_delete_empty_uuid_users():
    """Удаляет пользователей с пустым UUID с проверкой активных регистраций и связанных данных"""
    
    try:
        # Проверяем активные регистрации
        five_minutes_ago = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        
        column_names = await get_table_columns_cached('users')
        has_is_blocked = 'is_blocked' in column_names
        
        if has_is_blocked:
            check_q = (
                "SELECT COUNT(*) as count FROM users "
                "WHERE created_at >= ? "
                "AND COALESCE(is_blocked, 0) = 0"
            )
        else:
            check_q = (
                "SELECT COUNT(*) as count FROM users "
                "WHERE created_at >= ?"
            )
        
        check_result = await async_query_db(check_q, (five_minutes_ago,), one=True)
        recent_registrations = check_result['count'] if check_result else 0
        
        if recent_registrations > 0:
            return jsonify({
                "success": False,
                "error": f"Обнаружены активные регистрации ({recent_registrations} за последние 5 минут). Операция отменена для безопасности."
            }), 400
        
        # Получаем список пользователей без UUID для удаления
        if has_is_blocked:
            users_to_delete = await async_query_db(
                "SELECT telegram_id FROM users WHERE (xui_client_uuid IS NULL OR xui_client_uuid = '') AND COALESCE(is_blocked, 0) = 0",
                ()
            )
        else:
            users_to_delete = await async_query_db(
                "SELECT telegram_id FROM users WHERE xui_client_uuid IS NULL OR xui_client_uuid = ''",
                ()
            )
        
        if not users_to_delete:
            return jsonify({
                "success": True,
                "deleted_count": 0,
                "skipped_count": 0,
                "message": "Нет пользователей для удаления"
            })
        
        deleted_count = 0
        skipped_count = 0
        skipped_reasons = []
        
        # Удаляем пользователей по одному, проверяя связанные данные
        for user_row in users_to_delete:
            telegram_id = user_row['telegram_id']
            skip_reason = None
            
            try:
                # Проверяем наличие связанных данных
                # 1. Проверяем payments
                payments_count = await async_query_db(
                    "SELECT COUNT(*) as count FROM payments WHERE telegram_id = ?",
                    (telegram_id,), one=True
                )
                if payments_count and payments_count.get('count', 0) > 0:
                    skip_reason = f"Есть платежи ({payments_count['count']})"
                
                # 2. Проверяем promo_codes (активированные этим пользователем)
                if not skip_reason:
                    promo_count = await async_query_db(
                        "SELECT COUNT(*) as count FROM promo_codes WHERE activated_by_telegram_id = ?",
                        (telegram_id,), one=True
                    )
                    if promo_count and promo_count.get('count', 0) > 0:
                        skip_reason = f"Активировал промокоды ({promo_count['count']})"
                
                # 3. Проверяем client_recreation_errors
                if not skip_reason:
                    errors_count = await async_query_db(
                        "SELECT COUNT(*) as count FROM client_recreation_errors WHERE telegram_id = ?",
                        (telegram_id,), one=True
                    )
                    if errors_count and errors_count.get('count', 0) > 0:
                        skip_reason = f"Есть ошибки восстановления ({errors_count['count']})"
                
                # 4. Проверяем partner_accruals (как партнер или плательщик)
                if not skip_reason:
                    partner_count = await async_query_db(
                        "SELECT COUNT(*) as count FROM partner_accruals WHERE partner_id = ? OR payer_id = ?",
                        (telegram_id, telegram_id), one=True
                    )
                    if partner_count and partner_count.get('count', 0) > 0:
                        skip_reason = f"Есть партнерские начисления ({partner_count['count']})"
                
                # 5. Проверяем, не является ли пользователь пригласившим других (invited_by)
                if not skip_reason:
                    referrals_count = await async_query_db(
                        "SELECT COUNT(*) as count FROM users WHERE invited_by = ?",
                        (telegram_id,), one=True
                    )
                    if referrals_count and referrals_count.get('count', 0) > 0:
                        skip_reason = f"Пригласил других пользователей ({referrals_count['count']})"
                
                # Если нет причин для пропуска - удаляем
                if not skip_reason:
                    await async_execute_db(
                        "DELETE FROM referral_payment_bonus WHERE ref_user_id = ? OR invited_user_id = ?",
                        (telegram_id, telegram_id),
                    )
                    try:
                        await async_execute_db(
                            "DELETE FROM user_text_keys WHERE telegram_id = ?",
                            (telegram_id,),
                        )
                    except Exception:
                        pass
                    await async_execute_db("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))
                    deleted_count += 1
                else:
                    skipped_count += 1
                    skipped_reasons.append({
                        "telegram_id": telegram_id,
                        "reason": skip_reason
                    })
                    
            except Exception as user_error:
                # Если возникла ошибка при удалении конкретного пользователя (например, foreign key constraint)
                skipped_count += 1
                error_msg = str(user_error)
                if "foreign key" in error_msg.lower() or "constraint" in error_msg.lower():
                    skip_reason = "Ошибка foreign key constraint"
                else:
                    skip_reason = f"Ошибка: {error_msg[:100]}"
                skipped_reasons.append({
                    "telegram_id": telegram_id,
                    "reason": skip_reason
                })
                current_app.logger.warning(f"[API] Не удалось удалить пользователя {telegram_id}: {user_error}")
        
        current_app.logger.info(f"[API] Удалено пользователей без UUID: {deleted_count}, пропущено: {skipped_count}")
        
        result = {
            "success": True,
            "deleted_count": deleted_count,
            "skipped_count": skipped_count,
            "total_found": len(users_to_delete)
        }
        
        # Добавляем информацию о пропущенных только если их немного (чтобы не перегружать ответ)
        if skipped_count > 0 and skipped_count <= 50:
            result["skipped_reasons"] = skipped_reasons[:50]  # Ограничиваем до 50 записей
        
        return jsonify(result)
        
    except Exception as e:
        current_app.logger.error(f"Ошибка удаления пользователей без UUID: {e}", exc_info=True)
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500




async def _user_modal_squad_presets():
    """Пресеты сквадов из настроек Remnawave — для вкладки «Действия»."""
    presets = {
        'renew': {
            'uuid': '', 'name': '', 'label': 'Сквад при продлении',
        },
        'trial': {
            'uuid': '', 'name': '', 'label': 'Триал сквад',
        },
        'no_limit_plus': {
            'uuid': '', 'name': '', 'label': 'Squad No Limit+',
        },
    }
    keys = (
        ('renew', 'remnawave_default_internal_squad_uuid'),
        ('trial', 'remnawave_trial_internal_squad_uuid'),
        ('no_limit_plus', 'remnawave_traffic_exhausted_squad_uuid'),
    )
    try:
        await app_conf.load_settings()
        name_map = {}
        try:
            await remnawave_manager_instance._ensure_initialized()
            catalog = await remnawave_manager_instance.get_internal_squads() or []
            for sq in catalog:
                uid = str(sq.get('uuid') or '').strip()
                if uid:
                    name_map[uid] = (sq.get('name') or '').strip()
        except Exception as catalog_err:
            logger.debug(f'[API] squad catalog for user modal: {catalog_err}')
        for preset_key, setting_key in keys:
            uid = (app_conf.get(setting_key) or '').strip()
            presets[preset_key]['uuid'] = uid
            presets[preset_key]['name'] = name_map.get(uid) or ''
    except Exception as exc:
        logger.debug(f'[API] squad presets for user modal: {exc}')
    return presets


async def _user_modal_known_tags():
    """Уже использованные метки клиентов — для выбора в «Действиях»."""
    try:
        rows = await async_query_db(
            "SELECT user_tag, COUNT(*) AS c FROM users "
            "WHERE user_tag IS NOT NULL AND TRIM(user_tag) <> '' "
            "GROUP BY user_tag ORDER BY c DESC, user_tag ASC LIMIT 40"
        )
        return [str(r['user_tag']).strip() for r in (rows or []) if str(r['user_tag'] or '').strip()]
    except Exception as exc:
        logger.debug(f'[API] known tags for user modal: {exc}')
        return []


@api_bp.route('/users/<int:telegram_id>/rw-usage')
async def api_user_rw_usage(telegram_id: int):
    """Трафик клиента по дням из Remnawave (по умолчанию за 7 дней) — для карточки клиента."""
    try:
        try:
            days = int(request.args.get('days', 7))
        except (TypeError, ValueError):
            days = 7
        days = max(1, min(31, days))

        user_row = await async_query_db(
            "SELECT telegram_id, xui_client_uuid, remnawave_short_uuid, remnawave_user_id, "
            "remnawave_username, xui_client_email FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404

        user = dict(user_row)
        user_ref = user.get('remnawave_user_id') or user.get('remnawave_short_uuid') or user.get('xui_client_uuid')
        if not user_ref:
            return jsonify({'ok': True, 'days': days, 'series': None, 'message': 'Нет карточки Remnawave'})

        await app_conf.load_settings()
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=days - 1)
        series = await remnawave_manager_instance.get_user_usage_series(
            user_ref, start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d')
        )
        return jsonify({'ok': True, 'days': days, 'series': series})
    except Exception as e:
        logger.warning(f'[API] rw-usage {telegram_id}: {type(e).__name__}: {e}')
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>')
async def api_user_details(telegram_id: int):
    """API endpoint для получения детальной информации о пользователе в JSON формате."""
    try:
        
        # Проверяем наличие колонки is_blocked
        column_names = await get_table_columns_cached('users')
        has_is_blocked = 'is_blocked' in column_names
        has_trial_help = 'trial_help_sent' in column_names
        help_sent_sql = ', COALESCE(trial_help_sent, 0) as trial_help_sent' if has_trial_help else ', 0 as trial_help_sent'
        
        if has_is_blocked:
            user_row = await async_query_db(
                f"SELECT *, COALESCE(REDACTED_CONFIG_VALUE_mode, 'multi') as REDACTED_CONFIG_VALUE_mode, COALESCE(is_blocked, 0) as is_blocked, COALESCE(show_partner_program_button, '') as show_partner_program_button, COALESCE(partner_percent_rub, '') as partner_percent_rub, COALESCE(free_renewal_used, 0) as free_renewal_used{help_sent_sql} FROM users WHERE telegram_id = ?",
                (telegram_id,), one=True
            )
        else:
            user_row = await async_query_db(
                f"SELECT *, COALESCE(REDACTED_CONFIG_VALUE_mode, 'multi') as REDACTED_CONFIG_VALUE_mode, 0 as is_blocked, COALESCE(show_partner_program_button, '') as show_partner_program_button, COALESCE(partner_percent_rub, '') as partner_percent_rub, COALESCE(free_renewal_used, 0) as free_renewal_used{help_sent_sql} FROM users WHERE telegram_id = ?",
                (telegram_id,), one=True
            )
        
        if not user_row:
            return jsonify({
                'ok': False,
                'error': f'Пользователь с ID {telegram_id} не найден'
            }), 404
        
        user = dict(user_row)
        
        # Получаем данные Remnawave если есть любые идентификаторы Remnawave
        remnawave_data = None
        try_fetch_remna = (
            user.get('xui_client_uuid')
            or user.get('remnawave_short_uuid')
            or user.get('remnawave_username')
        )
        if try_fetch_remna:
            try:
                await app_conf.load_settings()
                
                await remnawave_manager_instance._ensure_initialized()

                async def _to_dict(remnawave_user):
                    if not remnawave_user:
                        return None
                    vless = getattr(remnawave_user, 'vless_uuid', None)
                    data = {
                        'remnawave_user_id': remnawave_user.id,
                        'username': remnawave_user.username,
                        'short_uuid': remnawave_user.short_uuid,
                        'uuid': str(vless) if vless is not None else None,
                        'vless_uuid': str(vless) if vless is not None else None,
                        'email': remnawave_user.email,
                        'status': str(remnawave_user.status).upper() if getattr(remnawave_user, 'status', None) else None,
                        'expire_at': getattr(remnawave_user, 'expire_at', None)
                            and remnawave_user.expire_at.isoformat(),
                        'traffic_limit_bytes': getattr(remnawave_user, 'traffic_limit_bytes', None),
                        'traffic_limit_strategy': getattr(remnawave_user, 'traffic_limit_strategy', None),
                    }
                    ut = getattr(remnawave_user, 'user_traffic', None)
                    if ut:
                        data['user_traffic'] = {
                            'used_traffic_bytes': getattr(ut, 'used_traffic_bytes', None),
                            'lifetime_used_traffic_bytes': getattr(ut, 'lifetime_used_traffic_bytes', None),
                            'online_at': getattr(ut, 'online_at', None) and ut.online_at.isoformat(),
                            'first_connected_at': getattr(ut, 'first_connected_at', None) and ut.first_connected_at.isoformat(),
                            'last_connected_node_uuid': getattr(ut, 'last_connected_node_uuid', None),
                        }
                    squads = getattr(remnawave_user, 'active_internal_squads', None) or []
                    if squads:
                        data['active_internal_squads'] = []
                        for sq in squads:
                            _sq_uid = getattr(sq, 'internal_squad_uuid', None) or getattr(sq, 'uuid', None) or getattr(sq, 'id', None)
                            data['active_internal_squads'].append({
                                'uuid': str(_sq_uid) if _sq_uid is not None else None,
                                'name': getattr(sq, 'name', None),
                                'tag': getattr(sq, 'tag', None),
                            })
                    return data

                remnawave_user = await remnawave_manager_instance.get_sdk_user_for_local_record(user)
                remnawave_data = await _to_dict(remnawave_user)
                if remnawave_data:
                    ut_data = remnawave_data.get('user_traffic') or {}
                    node_uuid = ut_data.get('last_connected_node_uuid')
                    if node_uuid:
                        try:
                            all_nodes = await remnawave_manager_instance.get_all_nodes()
                            if all_nodes:
                                node_map = {
                                    normalize_remnawave_node_uuid(n.get('uuid')): n.get('name')
                                    for n in all_nodes if n.get('uuid')
                                }
                                node_name = node_map.get(normalize_remnawave_node_uuid(str(node_uuid)))
                                if node_name:
                                    remnawave_data['user_traffic']['last_connected_node_name'] = node_name
                        except Exception as node_err:
                            current_app.logger.debug(
                                f"[API] Не удалось разрешить имя ноды для {telegram_id}: {node_err}"
                            )
                if remnawave_data is None:
                    current_app.logger.debug(f"[API] Remnawave пользователь не найден для {telegram_id}")
                    remnawave_data = None
            except Exception as e:
                current_app.logger.warning(f"[API] Ошибка получения данных Remnawave для пользователя {telegram_id}: {e}\n{traceback.format_exc()}")
                remnawave_data = None  # При исключении тоже возвращаем None
        
        # Получаем платежи
        payments_rows = await async_query_db(
            "SELECT * FROM payments WHERE telegram_id = ? ORDER BY created_at DESC LIMIT 50",
            (telegram_id,)
        )
        payments_raw = [dict(p) for p in payments_rows] if payments_rows else []
        
        # Обрабатываем платежи аналогично payments.py
        tariff_ids = set()
        traffic_topup_tariff_ids = set()
        payments = []
        for p in payments_raw:
            metadata_json = p.get('metadata_json')
            tariff_info = None
            payment_method = None
            payment_type = None
            paid_instrument = ""
            
            # Определяем метод платежа из payment_id или metadata
            payment_id = p.get('payment_id', '')
            if payment_id.startswith('WATA2_'):
                payment_method = 'Wata 2'
            elif payment_id.startswith('WATA_'):
                payment_method = 'Wata'
            elif payment_id.startswith('PAYDEX_'):
                payment_method = 'Paydex'
            elif payment_id.startswith('PLATEGA_'):
                payment_method = 'Platega'
            elif payment_id.startswith('YOOMONEY_'):
                payment_method = 'YooMoney'
            elif payment_id.startswith('YK_') or 'yookassa' in payment_id.lower():
                payment_method = 'YooKassa'
            elif payment_id.startswith('CRYPTOBOT_') or payment_id.startswith('CRYPTO_'):
                payment_method = 'CryptoBot'
            elif payment_id.startswith('TGSTAR_'):
                payment_method = 'TG Star'
            elif payment_id.startswith('USDT_'):
                payment_method = 'USDT'
            
            if metadata_json:
                try:
                    metadata = json.loads(metadata_json)
                    payment_type = metadata.get('payment_type')
                    from src.pay.paid_instrument import paid_instrument_from_metadata
                    paid_instrument = paid_instrument_from_metadata(metadata)
                    
                    # Если метод не определен из payment_id, пробуем из metadata
                    if not payment_method:
                        payment_method = metadata.get('payment_method') or metadata.get('cms_name')
                        if payment_method:
                            # Нормализуем название метода
                            payment_method_lower = str(payment_method).lower()
                            if 'wata2' in payment_method_lower:
                                payment_method = 'Wata 2'
                            elif 'wata' in payment_method_lower:
                                payment_method = 'Wata'
                            elif 'paydex' in payment_method_lower:
                                payment_method = 'Paydex'
                            elif 'platega' in payment_method_lower or 'sbp' in payment_method_lower:
                                payment_method = 'Platega'
                            elif 'yookassa' in payment_method_lower or 'yk' in payment_method_lower:
                                payment_method = 'YooKassa'
                            elif 'yoomoney' in payment_method_lower:
                                payment_method = 'YooMoney'
                            elif 'cryptobot' in payment_method_lower:
                                payment_method = 'CryptoBot'
                            elif 'tgstar' in payment_method_lower:
                                payment_method = 'TG Star'
                            elif 'usdt' in payment_method_lower:
                                payment_method = 'USDT'
                        if not payment_method and str(metadata.get('yookassa_shop_id') or '').strip():
                            payment_method = 'YooKassa'
                    
                    # Обработка тарифов в зависимости от типа платежа
                    if payment_type == 'device_limit_upgrade':
                        # Расширение лимита устройств
                        try:
                            old_limit = int(metadata.get('old_limit') or 0)
                        except (ValueError, TypeError):
                            old_limit = 0
                        try:
                            new_limit = int(metadata.get('new_limit') or 0)
                        except (ValueError, TypeError):
                            new_limit = 0
                        tariff_info = {
                            'type': 'device_upgrade',
                            'old_limit': old_limit,
                            'new_limit': new_limit,
                        }
                    elif payment_type == 'traffic_renewal':
                        # Для продления трафика используем тарифы докупки трафика
                        tariff_id = metadata.get('tariff_id')
                        traffic_to_add_gb = metadata.get('traffic_to_add_gb') or metadata.get('traffic_gb_to_add') or metadata.get('traffic_gb')
                        if tariff_id:
                            try:
                                tariff_id_int = int(tariff_id)
                                traffic_topup_tariff_ids.add(tariff_id_int)
                                tariff_info = {
                                    'id': tariff_id_int,
                                    'type': 'traffic_topup',
                                    'traffic_gb': traffic_to_add_gb
                                }
                            except (ValueError, TypeError):
                                if traffic_to_add_gb:
                                    tariff_info = {'type': 'traffic_topup', 'traffic_gb': traffic_to_add_gb}
                                else:
                                    tariff_info = None
                        elif traffic_to_add_gb:
                            tariff_info = {'type': 'traffic_topup', 'traffic_gb': traffic_to_add_gb}
                        else:
                            tariff_info = None
                    else:
                        # Для обычных платежей используем тарифы подписки
                        tariff_id = metadata.get('tariff_id')
                        subscription_days = metadata.get('REDACTED_CONFIG_VALUE_days') or metadata.get('days')
                        
                        # Если tariff_id не найден в metadata, пытаемся извлечь его из payload (для CryptoBot)
                        if not tariff_id and payment_method == 'CryptoBot':
                            payload_str = metadata.get('payload', '')
                            if payload_str and '|' in payload_str:
                                try:
                                    # Формат payload: "user_id|tariff_id|days|limit_ip"
                                    parts = payload_str.split('|')
                                    if len(parts) >= 2:
                                        tariff_id = parts[1]
                                        if not subscription_days and len(parts) >= 3:
                                            subscription_days = parts[2]
                                except (ValueError, IndexError):
                                    pass
                        
                        # Лимит устройств из metadata (значение на момент покупки)
                        try:
                            md_limit_ip = int(metadata.get('limit_ip') or 0)
                        except (ValueError, TypeError):
                            md_limit_ip = 0
                        if tariff_id:
                            try:
                                tariff_id_int = int(tariff_id)
                                tariff_ids.add(tariff_id_int)
                                tariff_info = {
                                    'id': tariff_id_int,
                                    'type': 'REDACTED_CONFIG_VALUE',
                                    'days': subscription_days,
                                    'limit_ip': md_limit_ip,
                                }
                            except (ValueError, TypeError):
                                if subscription_days:
                                    tariff_info = {'type': 'REDACTED_CONFIG_VALUE', 'days': subscription_days, 'limit_ip': md_limit_ip}
                                else:
                                    tariff_info = None
                        elif subscription_days:
                            tariff_info = {'type': 'REDACTED_CONFIG_VALUE', 'days': subscription_days, 'limit_ip': md_limit_ip}
                        else:
                            tariff_info = None
                except:
                    pass
            
            # Если метод все еще не определен, используем "Неизвестно"
            if not payment_method:
                payment_method = 'Неизвестно'
            
            # Нормализуем название метода для CSS класса
            payment_method_normalized = payment_method.lower().replace(' ', '-').replace('_', '-')
            if payment_method_normalized == 'tg-star':
                payment_method_normalized = 'tg-star'
            elif payment_method_normalized == 'tgstar':
                payment_method_normalized = 'tg-star'
            
            # Извлекаем ID без префикса для копирования
            if payment_id:
                clean_id = payment_id
                prefixes = ['WATA_', 'PAYDEX_', 'PLATEGA_', 'YOOMONEY_', 'YK_', 'CRYPTOBOT_', 'CRYPTO_', 'TGSTAR_', 'USDT_']
                for prefix in prefixes:
                    if clean_id.startswith(prefix):
                        clean_id = clean_id[len(prefix):]
                        break
                p['payment_id_clean'] = clean_id
            else:
                p['payment_id_clean'] = payment_id
            
            p['tariff_info'] = tariff_info
            p['payment_method'] = payment_method
            p['payment_method_normalized'] = payment_method_normalized
            p['paid_instrument'] = paid_instrument
            p['payment_type'] = payment_type
            payments.append(p)
        
        # Получаем названия тарифов подписки (+ limit_ip / traffic_gb для подробного отображения)
        tariffs = {}
        if tariff_ids:
            tariff_ids_list = list(tariff_ids)
            q = (
                "SELECT id, name, days, "
                "COALESCE(limit_ip, 0)  AS limit_ip, "
                "COALESCE(traffic_gb, 0) AS traffic_gb "
                f"FROM tariffs WHERE id IN ({','.join(['?']*len(tariff_ids_list))})"
            )
            for t in (await async_query_db(q, tariff_ids_list)):
                t_dict = dict(t)
                tariffs[t_dict['id']] = {
                    'name':       t_dict['name'],
                    'days':       t_dict['days'],
                    'limit_ip':   int(t_dict.get('limit_ip')   or 0),
                    'traffic_gb': int(t_dict.get('traffic_gb') or 0),
                }
        
        # Получаем названия тарифов докупки трафика
        traffic_topup_tariffs = {}
        if traffic_topup_tariff_ids:
            traffic_topup_tariff_ids_list = list(traffic_topup_tariff_ids)
            q = f"SELECT id, name, traffic_gb FROM traffic_topup_tariffs WHERE id IN ({','.join(['?']*len(traffic_topup_tariff_ids_list))})"
            for t in (await async_query_db(q, traffic_topup_tariff_ids_list)):
                t_dict = dict(t)
                traffic_topup_tariffs[t_dict['id']] = {'name': t_dict['name'], 'traffic_gb': t_dict['traffic_gb']}
        
        # Добавляем информацию о тарифах в каждый платеж
        for p in payments:
            tariff_info = p.get('tariff_info')
            if tariff_info and tariff_info.get('id'):
                tariff_id = tariff_info['id']
                if tariff_info['type'] == 'traffic_topup' and tariff_id in traffic_topup_tariffs:
                    p['tariff_title'] = traffic_topup_tariffs[tariff_id]['name']
                    p['tariff_name'] = traffic_topup_tariffs[tariff_id]['name']
                elif tariff_info['type'] == 'REDACTED_CONFIG_VALUE' and tariff_id in tariffs:
                    p['tariff_title'] = tariffs[tariff_id]['name']
                    p['tariff_name'] = tariffs[tariff_id]['name']
        
        # Получаем промокоды
        promo_rows = await async_query_db(
            "SELECT code, used_at FROM promo_redemptions WHERE telegram_id = ? ORDER BY used_at DESC",
            (telegram_id,)
        )
        promo = [dict(p) for p in promo_rows] if promo_rows else []
        
        # Сотрудничество: в карточке только счётчики. Тяжёлые JOIN по платежам
        # и список 10k+ приглашённых — отдельные endpoint'ы, иначе модалка виснет.
        referrals = []
        referrals_stats = _empty_cooperation_stats()
        try:
            await _ensure_cooperation_indexes()
            count_rows = await async_query_db(
                """
                SELECT CASE WHEN COALESCE(invited_by_method, '') = 'partner' THEN 'partner' ELSE 'regular' END AS kind,
                       COUNT(*) AS c
                FROM users
                WHERE invited_by = ?
                GROUP BY kind
                """,
                (telegram_id,),
            )
            for row in count_rows or []:
                key = 'partners' if row['kind'] == 'partner' else 'regular'
                referrals_stats[key]['count'] = int(row['c'] or 0)
        except Exception as exc:
            logger.warning(f"[API] cooperation counts in user details failed: {exc}")
        
        # Получаем информацию о пригласившем
        inviter = None
        if user.get('invited_by'):
            inviter_row = await async_query_db(
                "SELECT telegram_id, username FROM users WHERE telegram_id = ?",
                (user['invited_by'],), one=True
            )
            if inviter_row:
                inviter = dict(inviter_row)
        
        # Получаем ссылку на страницу подписки
        sub_page_link = None
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'sub_page_url'", (), one=True)
            base = (row['value'].strip() if row and row['value'] else '')
            uuid = (user.get('xui_client_uuid') or '').strip()
            if base and uuid:
                base = base.rstrip('/')
                sub_page_link = f"{base}/sub/{uuid}"
        except Exception:
            sub_page_link = None
        
        # Получаем ссылку на страницу подключения (для API запросов)
        connect_page_link = None
        try:
            row = await async_query_db("SELECT value FROM settings WHERE key = 'connect_page_url'", (), one=True)
            base = (row['value'].strip() if row and row['value'] else '')
            uuid = (user.get('xui_client_uuid') or '').strip()
            if base and uuid:
                base = base.rstrip('/')
                connect_page_link = f"{base}/sub/{uuid}"
        except Exception:
            connect_page_link = None

        bot_url_page = ''
        site_url_page = ''
        try:
            url_rows = await async_query_db(
                "SELECT key, value FROM settings WHERE key IN ('bot_url_page', 'site_url_page')",
            )
            url_map = {r['key']: (r['value'] or '').strip().rstrip('/') for r in (url_rows or [])}
            bot_url_page = url_map.get('bot_url_page', '')
            site_url_page = url_map.get('site_url_page', '')
        except Exception:
            pass
        
        # Дата окончания: naive в БД = МСК (как в xuiweb/subpage), не UTC
        user['REDACTED_CONFIG_VALUE_end_date'] = subscription_end_to_utc_iso(user.get('REDACTED_CONFIG_VALUE_end_date'))
        
        return jsonify({
            'ok': True,
            'data': {
                'user': user,
                'remnawave': remnawave_data,
                'payments': payments,
                'tariffs': tariffs,
                'traffic_topup_tariffs': traffic_topup_tariffs,
                'promo': promo,
                'referrals': referrals,
                'referrals_stats': referrals_stats,
                'cooperation_paged': True,
                'inviter': inviter,
                'sub_page_link': sub_page_link,
                'connect_page_link': connect_page_link,
                'bot_url_page': bot_url_page,
                'site_url_page': site_url_page,
                'squad_presets': await _user_modal_squad_presets(),
                'known_tags': await _user_modal_known_tags(),
            }
        })
        
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при получении данных пользователя {telegram_id}: {e}\n{error_traceback}")
        return jsonify({
            'ok': False,
            'error': str(e),
            'traceback': error_traceback
        }), 500


@api_bp.route('/users/merge/source/<int:telegram_id>')
async def api_merge_source(telegram_id: int):
    """Карточка клиента для модалки объединения аккаунтов."""
    from web_admin.core.user_merge import MergeError, load_merge_source

    try:
        card = await load_merge_source(telegram_id)
        public = {k: v for k, v in card.items() if not str(k).startswith('_')}
        return jsonify({'ok': True, 'client': public})
    except MergeError as e:
        return jsonify({'ok': False, 'error': str(e)}), 404
    except Exception as e:
        current_app.logger.error(f'[API] merge source {telegram_id}: {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/merge/preview', methods=['POST'])
async def api_merge_preview():
    """Превью итогового клиента по выбранным полям (без записи)."""
    from web_admin.core.user_merge import MergeError, compute_merge_preview, load_merge_source

    try:
        data = await request.get_json(force=True) or {}
        id1 = int(data.get('id1') or 0)
        id2 = int(data.get('id2') or 0)
        if id1 <= 0 or id2 <= 0:
            return jsonify({'ok': False, 'error': 'Укажите два ID клиента'}), 400
        if id1 == id2:
            return jsonify({'ok': False, 'error': 'Нужны два разных клиента'}), 400
        left = await load_merge_source(id1)
        right = await load_merge_source(id2)
        if int(left['telegram_id']) == int(right['telegram_id']):
            return jsonify({'ok': False, 'error': 'Это один и тот же клиент'}), 400
        preview = compute_merge_preview(left, right, data)
        return jsonify({'ok': True, **preview})
    except MergeError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f'[API] merge preview: {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/merge', methods=['POST'])
async def api_merge_users():
    """Объединяет два аккаунта: лишний удаляется, выбранный TG ID становится итоговым."""
    from web_admin.core.user_merge import MergeError, execute_merge

    id1 = 0
    id2 = 0
    try:
        data = await request.get_json(force=True) or {}
        id1 = int(data.get('id1') or 0)
        id2 = int(data.get('id2') or 0)
        if id1 <= 0 or id2 <= 0:
            return jsonify({'ok': False, 'error': 'Укажите два ID клиента'}), 400
        result = await execute_merge(id1, id2, data)
        keep_id = result.get('keep_telegram_id')
        drop_id = result.get('drop_telegram_id')
        before = result.get('before') or {}
        remna = result.get('remnawave') or {}
        await log_admin_action(
            action_type='merge_users',
            target_type='user',
            target_id=keep_id,
            summary=f'Объединены {id1} + {id2} → {keep_id} (удалён {drop_id})',
            details={
                'id_a': id1,
                'id_b': id2,
                'keep_telegram_id': keep_id,
                'drop_telegram_id': drop_id,
                'before_a': json.dumps(before.get('a') or {}, ensure_ascii=False, default=str),
                'before_b': json.dumps(before.get('b') or {}, ensure_ascii=False, default=str),
                'result_uuid': (result.get('result') or {}).get('uuid'),
                'result_rw_username': (result.get('result') or {}).get('remnawave_username'),
                'result_email': (result.get('result') or {}).get('email'),
                'result_end': (result.get('result') or {}).get('REDACTED_CONFIG_VALUE_end'),
                'result_traffic': (result.get('result') or {}).get('traffic_limit_label'),
                'result_limit_ip': (result.get('result') or {}).get('limit_ip'),
                'result_regtype': (result.get('result') or {}).get('registration_type'),
                'result_partner_balance': (result.get('result') or {}).get('partner_balance_rub'),
                'merge_days': (result.get('choices') or {}).get('merge_days'),
                'remnawave_drop_deleted': remna.get('drop_deleted'),
                'remnawave_keep_updated': remna.get('keep_updated'),
                'remnawave_error': remna.get('error'),
            },
            success=True,
        )
        return jsonify({
            'ok': True,
            'keep_telegram_id': keep_id,
            'drop_telegram_id': drop_id,
            'result': result.get('result'),
            'remnawave': remna,
        })
    except MergeError as e:
        await log_admin_action(
            action_type='merge_users',
            target_type='user',
            target_id=id1 or id2 or '',
            summary='Объединение не выполнено',
            details={'id_a': id1, 'id_b': id2, 'error': str(e)},
            success=False,
            error_message=str(e),
        )
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f'[API] merge execute: {e}\n{traceback.format_exc()}')
        await log_admin_action(
            action_type='merge_users',
            target_type='user',
            target_id=id1 or id2 or '',
            summary='Ошибка объединения аккаунтов',
            details={'id_a': id1, 'id_b': id2, 'error': str(e)},
            success=False,
            error_message=str(e)[:2000],
        )
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/cooperation-stats')
async def api_user_cooperation_stats(telegram_id: int):
    """Агрегаты платежей/бонусов для вкладки Сотрудничество (без списка приглашённых)."""
    try:
        owner = await async_query_db(
            "SELECT telegram_id FROM users WHERE telegram_id = ?",
            (telegram_id,),
            one=True,
        )
        if not owner:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404
        return jsonify({'ok': True, 'stats': await _cooperation_stats(telegram_id)})
    except Exception as exc:
        logger.error(f"[API] cooperation stats failed for {telegram_id}: {exc}")
        return jsonify({'ok': False, 'error': str(exc)}), 500


@api_bp.route('/users/<int:telegram_id>/cooperation')
async def api_user_cooperation(telegram_id: int):
    """Страница списка приглашённых для вкладки Сотрудничество.

    Не отдаёт весь список: LIMIT/OFFSET + поиск. Сводка считается отдельно
    агрегатами, чтобы модалка открывалась у партнёров с десятками тысяч приглашённых.
    """
    try:
        kind = (request.args.get('kind') or 'partner').strip().lower()
        if kind not in ('partner', 'regular'):
            return jsonify({'ok': False, 'error': 'invalid_kind'}), 400
        try:
            page = max(1, int(request.args.get('page') or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            per_page = int(request.args.get('per_page') or 5)
        except (TypeError, ValueError):
            per_page = 5
        per_page = min(max(per_page, 1), 20)
        query = (request.args.get('q') or '').strip()

        await _ensure_cooperation_indexes()
        owner = await async_query_db(
            "SELECT telegram_id FROM users WHERE telegram_id = ?",
            (telegram_id,),
            one=True,
        )
        if not owner:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        where = ["invited_by = ?"]
        params: list = [telegram_id]
        if kind == 'partner':
            where.append("COALESCE(invited_by_method, '') = 'partner'")
        else:
            where.append("COALESCE(invited_by_method, '') != 'partner'")
        if query:
            where.append("(CAST(telegram_id AS TEXT) LIKE ? OR IFNULL(username, '') LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like])
        where_sql = " AND ".join(where)

        total_row = await async_query_db(
            f"SELECT COUNT(*) AS c FROM users WHERE {where_sql}",
            tuple(params),
            one=True,
        )
        total = int((total_row or {}).get('c') or 0)
        pages = max(1, math.ceil(total / per_page)) if total else 1
        page = min(page, pages)
        offset = (page - 1) * per_page

        rows = await async_query_db(
            f"""
            SELECT telegram_id, username, COALESCE(invited_by_method, '') AS invited_by_method
            FROM users
            WHERE {where_sql}
            ORDER BY telegram_id DESC
            LIMIT ? OFFSET ?
            """,
            tuple(params + [per_page, offset]),
        )
        items = await _enrich_cooperation_page(telegram_id, rows or [], kind == 'partner')
        return jsonify({
            'ok': True,
            'kind': kind,
            'page': page,
            'per_page': per_page,
            'total': total,
            'pages': pages,
            'items': items,
        })
    except Exception as exc:
        logger.error(f"[API] cooperation list failed for {telegram_id}: {exc}")
        return jsonify({'ok': False, 'error': str(exc)}), 500


@api_bp.route('/remnawave/add-traffic', methods=['POST'])
async def api_remnawave_add_traffic():
    """
    Добавить трафик (GB) пользователю Remnawave.
    Body: { telegram_id: int, gb: number }
    """
    try:
        data = await request.get_json(force=True)
        telegram_id = int(data.get('telegram_id', 0))
        gb = float(data.get('gb', 0))
        if telegram_id <= 0 or gb <= 0:
            return jsonify({'ok': False, 'error': 'invalid_payload'}), 400

        user_row = await async_query_db(
            "SELECT * FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        user = dict(user_row)

        # Получаем Remnawave пользователя (повторяем логику поиска)
        await app_conf.load_settings()
        
        await remnawave_manager_instance._ensure_initialized()

        async def _find_remna_user(u):
            return await remnawave_manager_instance.get_sdk_user_for_local_record(u)

        remna_user = await _find_remna_user(user)
        if not remna_user:
            return jsonify({'ok': False, 'error': 'remnawave_user_not_found'}), 404

        current_limit = getattr(remna_user, 'traffic_limit_bytes', None) or 0
        add_bytes = int(gb * (1024 ** 3))
        new_limit = current_limit + add_bytes

        # Обновляем лимит
        await remnawave_manager_instance._sdk.users.update_user(
            UpdateUserBodyDto(id=remna_user.id, traffic_limit_bytes=new_limit)
        )

        await log_admin_action(
            action_type='add_traffic_gb',
            target_type='user',
            target_id=telegram_id,
            summary=f'+{gb:g} GB',
            details={'gb': gb, 'new_limit_bytes': new_limit},
            success=True,
        )
        return jsonify({'ok': True, 'new_limit_bytes': new_limit})
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при добавлении трафика Remnawave: {e}\n{error_traceback}")
        return jsonify({'ok': False, 'error': str(e), 'traceback': error_traceback}), 500


@api_bp.route('/remnawave/reset-traffic', methods=['POST'])
async def api_remnawave_reset_traffic():
    """
    Сбросить использованный трафик пользователю Remnawave (лимит не меняется).
    Body: { telegram_id: int }
    """
    try:
        data = await request.get_json(force=True)
        telegram_id = int(data.get('telegram_id', 0))
        if telegram_id <= 0:
            return jsonify({'ok': False, 'error': 'invalid_payload'}), 400

        user_row = await async_query_db(
            "SELECT * FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        await app_conf.load_settings()
        await remnawave_manager_instance._ensure_initialized()

        remna_user = await remnawave_manager_instance.get_sdk_user_for_local_record(dict(user_row))
        if not remna_user:
            return jsonify({'ok': False, 'error': 'remnawave_user_not_found'}), 404

        traffic = getattr(remna_user, 'user_traffic', None)
        used_before = int(getattr(traffic, 'used_traffic_bytes', 0) or 0) if traffic else 0

        await remnawave_manager_instance._sdk.users.reset_user_traffic(remna_user.id)

        used_gb = used_before / (1024 ** 3)
        await log_admin_action(
            action_type='reset_traffic',
            target_type='user',
            target_id=telegram_id,
            summary=f'Сброс трафика (было использовано {used_gb:.2f} GB)',
            details={'used_before_bytes': used_before},
            success=True,
        )
        return jsonify({'ok': True, 'used_before_bytes': used_before})
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при сбросе трафика Remnawave: {e}\n{error_traceback}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/remnawave/reduce-traffic', methods=['POST'])
async def api_remnawave_reduce_traffic():
    """
    Уменьшить трафик (GB) пользователю Remnawave.
    Body: { telegram_id: int, gb: number }
    """
    try:
        data = await request.get_json(force=True)
        telegram_id = int(data.get('telegram_id', 0))
        gb = float(data.get('gb', 0))
        if telegram_id <= 0 or gb <= 0:
            return jsonify({'ok': False, 'error': 'invalid_payload'}), 400

        user_row = await async_query_db(
            "SELECT * FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        user = dict(user_row)

        # Получаем Remnawave пользователя (повторяем логику поиска)
        await app_conf.load_settings()
        
        await remnawave_manager_instance._ensure_initialized()

        async def _find_remna_user(u):
            return await remnawave_manager_instance.get_sdk_user_for_local_record(u)

        remna_user = await _find_remna_user(user)
        if not remna_user:
            return jsonify({'ok': False, 'error': 'remnawave_user_not_found'}), 404

        current_limit = getattr(remna_user, 'traffic_limit_bytes', None) or 0
        reduce_bytes = int(gb * (1024 ** 3))
        new_limit = max(0, current_limit - reduce_bytes)  # Не позволяем уйти в отрицательные значения

        # Обновляем лимит
        await remnawave_manager_instance._sdk.users.update_user(
            UpdateUserBodyDto(id=remna_user.id, traffic_limit_bytes=new_limit)
        )

        await log_admin_action(
            action_type='reduce_traffic_gb',
            target_type='user',
            target_id=telegram_id,
            summary=f'−{gb:g} GB',
            details={'gb': gb, 'new_limit_bytes': new_limit},
            success=True,
        )
        return jsonify({'ok': True, 'new_limit_bytes': new_limit})
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при уменьшении трафика Remnawave: {e}\n{error_traceback}")
        return jsonify({'ok': False, 'error': str(e), 'traceback': error_traceback}), 500


def _internal_squad_uuids(remna_user):
    """Текущие UUID internal squads пользователя Remnawave без дублей."""
    from uuid import UUID

    out = []
    seen = set()
    for sq in getattr(remna_user, 'active_internal_squads', None) or []:
        raw = getattr(sq, 'internal_squad_uuid', None) or getattr(sq, 'uuid', None) or getattr(sq, 'id', None)
        if raw is None:
            continue
        try:
            uid = raw if isinstance(raw, UUID) else UUID(str(raw))
        except (ValueError, TypeError, AttributeError):
            continue
        key = str(uid)
        if key in seen:
            continue
        seen.add(key)
        out.append(uid)
    return out


async def _squad_name_by_uuid(squad_uuid_obj) -> str:
    squad_name = str(squad_uuid_obj)
    squads_list = await remnawave_manager_instance.get_internal_squads()
    if squads_list:
        for sq in squads_list:
            if sq.get('uuid') == str(squad_uuid_obj):
                return sq.get('name') or squad_name
    return squad_name


@api_bp.route('/remnawave/internal-squads', methods=['GET'])
async def api_remnawave_internal_squads():
    """Список internal squads из Remnawave (для выбора в карточке клиента)."""
    try:
        await app_conf.load_settings()
        await remnawave_manager_instance._ensure_initialized()
        squads = await remnawave_manager_instance.get_internal_squads()
        if squads is None:
            return jsonify({'ok': False, 'error': 'fetch_failed'}), 502
        return jsonify({'ok': True, 'squads': squads})
    except Exception as e:
        current_app.logger.error(f"[API] Ошибка получения internal squads: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/remnawave/routadmin', methods=['GET'])
async def api_remnawave_routadmin_status():
    try:
        await app_conf.load_settings()
        from web_admin.core.routadmin import status as routadmin_status

        return jsonify(await routadmin_status())
    except Exception as e:
        current_app.logger.error(f"[API] routadmin status: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/remnawave/routadmin/bootstrap', methods=['POST'])
async def api_remnawave_routadmin_bootstrap():
    try:
        await app_conf.load_settings()
        from web_admin.core.routadmin import bootstrap as routadmin_bootstrap

        out = await routadmin_bootstrap()
        code = 200 if out.get('ok') else 502
        return jsonify(out), code
    except Exception as e:
        current_app.logger.error(f"[API] routadmin bootstrap: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/remnawave/routadmin/client', methods=['POST'])
async def api_remnawave_routadmin_client():
    try:
        await app_conf.load_settings()
        from web_admin.core.routadmin import save_client_id

        data = await request.get_json(silent=True) or {}
        out = await save_client_id(data.get('client_id'))
        code = 200 if out.get('ok') else 400
        return jsonify(out), code
    except Exception as e:
        current_app.logger.error(f"[API] routadmin client: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/remnawave/set-squad', methods=['POST'])
async def api_remnawave_set_squad():
    """
    Назначить internal squad пользователю Remnawave.
    Body: { telegram_id: int, squad_uuid: str, mode?: 'add'|'replace'|'remove', replace_uuid?: str }
    mode=add — добавить UUID к текущим сквадам.
    mode=replace — заменить replace_uuid на squad_uuid, остальные оставить.
    mode=remove — убрать squad_uuid из списка.
    """
    from uuid import UUID

    try:
        data = await request.get_json(force=True)
        telegram_id = int(data.get('telegram_id', 0))
        squad_uuid = (data.get('squad_uuid') or '').strip()
        mode = (data.get('mode') or 'replace').strip().lower()
        replace_uuid_raw = (data.get('replace_uuid') or '').strip()
        if telegram_id <= 0 or not squad_uuid:
            return jsonify({'ok': False, 'error': 'invalid_payload'}), 400
        if mode not in ('add', 'replace', 'remove'):
            return jsonify({'ok': False, 'error': 'invalid_mode'}), 400
        try:
            squad_uuid_obj = UUID(squad_uuid)
        except ValueError:
            return jsonify({'ok': False, 'error': 'invalid_squad_uuid'}), 400

        replace_uuid_obj = None
        if replace_uuid_raw:
            try:
                replace_uuid_obj = UUID(replace_uuid_raw)
            except ValueError:
                return jsonify({'ok': False, 'error': 'invalid_replace_uuid'}), 400

        user_row = await async_query_db(
            "SELECT * FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        user = dict(user_row)
        await app_conf.load_settings()
        await remnawave_manager_instance._ensure_initialized()

        remna_user = await remnawave_manager_instance.get_sdk_user_for_local_record(user)

        if not remna_user:
            return jsonify({'ok': False, 'error': 'remnawave_user_not_found'}), 404

        current = _internal_squad_uuids(remna_user)
        current_keys = {str(u) for u in current}

        if mode == 'add':
            if str(squad_uuid_obj) not in current_keys:
                current.append(squad_uuid_obj)
        elif mode == 'remove':
            current = [u for u in current if u != squad_uuid_obj]
        else:
            if replace_uuid_obj is not None:
                current = [u for u in current if u != replace_uuid_obj]
                if squad_uuid_obj not in current:
                    current.append(squad_uuid_obj)
            else:
                current = [squad_uuid_obj]

        await remnawave_manager_instance._sdk.users.update_user(
            UpdateUserBodyDto(id=remna_user.id, active_internal_squads=current)
        )

        squad_name = await _squad_name_by_uuid(squad_uuid_obj)
        if mode == 'add':
            action_type, summary = 'add_squad', f'Squad +: {squad_name}'
        elif mode == 'remove':
            action_type, summary = 'remove_squad', f'Squad −: {squad_name}'
        else:
            action_type, summary = 'set_squad', f'Squad: {squad_name}'

        await log_admin_action(
            action_type=action_type,
            target_type='user',
            target_id=telegram_id,
            summary=summary,
            details={
                'squad_uuid': str(squad_uuid_obj),
                'squad_name': squad_name,
                'mode': mode,
                'replace_uuid': str(replace_uuid_obj) if replace_uuid_obj else None,
            },
            success=True,
        )
        return jsonify({
            'ok': True,
            'squad_uuid': str(squad_uuid_obj),
            'squad_name': squad_name,
            'mode': mode,
        })
    except Exception as e:
        current_app.logger.error(f"[API] Ошибка смены squad Remnawave: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/remnawave/set-status', methods=['POST'])
async def api_remnawave_set_status():
    """
    Сменить статус пользователя в Remnawave (ACTIVE / DISABLED).
    Body: { telegram_id: int, status: 'ACTIVE'|'DISABLED' }
    """
    try:
        data = await request.get_json(force=True)
        telegram_id = int(data.get('telegram_id', 0))
        status_raw = str(data.get('status') or '').strip().upper()
        if telegram_id <= 0 or status_raw not in ('ACTIVE', 'DISABLED'):
            return jsonify({'ok': False, 'error': 'invalid_payload'}), 400

        user_row = await async_query_db(
            "SELECT * FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        user = dict(user_row)
        await app_conf.load_settings()
        await remnawave_manager_instance._ensure_initialized()
        if remnawave_manager_instance._sdk is None:
            return jsonify({'ok': False, 'error': 'remnawave_unavailable'}), 503

        remna_user = await remnawave_manager_instance.get_sdk_user_for_local_record(user)
        if not remna_user:
            return jsonify({'ok': False, 'error': 'remnawave_user_not_found'}), 404

        old_status = str(getattr(remna_user, 'status', '') or '').upper()
        if status_raw == 'ACTIVE':
            await remnawave_manager_instance._sdk.users.enable_user(int(remna_user.id))
        else:
            await remnawave_manager_instance._sdk.users.disable_user(int(remna_user.id))

        await log_admin_action(
            action_type='set_rw_status',
            target_type='user',
            target_id=telegram_id,
            summary=f'{old_status or "—"} → {status_raw}',
            details={'old_status': old_status or None, 'status': status_raw},
            success=True,
        )
        return jsonify({'ok': True, 'status': status_raw, 'old_status': old_status or None})
    except Exception as e:
        current_app.logger.error(f"[API] Ошибка смены статуса Remnawave: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/partner-percent', methods=['POST'])
async def api_set_partner_percent(telegram_id: int):
    """
    Установить индивидуальный процент партнёра для пользователя.
    Body: { "percent": null | number } (null для сброса на глобальную настройку, число 0-100 для установки)
    """
    try:
        data = await request.get_json(force=True)
        percent = data.get('percent')
        
        
        # Проверяем существование пользователя
        user_row = await async_query_db(
            "SELECT telegram_id FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404
        
        # Проверяем наличие поля в таблице
        column_names = await get_table_columns_cached('users')
        has_field = 'partner_percent_rub' in column_names
        
        if not has_field:
            await async_execute_db("ALTER TABLE users ADD COLUMN partner_percent_rub REAL DEFAULT NULL", ())
        
        # Валидация процента
        if percent is not None:
            try:
                percent_float = float(percent)
                if percent_float < 0 or percent_float > 100:
                    return jsonify({'ok': False, 'error': 'invalid_percent_range', 'message': 'Процент должен быть от 0 до 100'}), 400
                percent_value = percent_float
            except (ValueError, TypeError):
                return jsonify({'ok': False, 'error': 'invalid_percent_format', 'message': 'Процент должен быть числом'}), 400
        else:
            percent_value = None
        
        # Обновляем значение
        await async_execute_db(
            "UPDATE users SET partner_percent_rub = ? WHERE telegram_id = ?",
            (percent_value, telegram_id)
        )
        
        return jsonify({
            'ok': True,
            'percent': percent_value,
            'message': 'Процент партнёра обновлён' if percent_value is not None else 'Процент сброшен на глобальную настройку'
        })
        
    except Exception as e:
        logger.error(f"Ошибка обновления процента партнёра для пользователя {telegram_id}: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/change-invite-method', methods=['POST'])
async def api_change_invite_method(telegram_id: int):
    """
    Сменить тип приглашения приглашённого клиента: реферал <-> партнёр.
    Меняет users.invited_by_method ('referral'/'partner') для указанного клиента.
    Body: { "method": "referral" | "partner" }
    """
    try:
        data = await request.get_json(force=True)
        method = str((data or {}).get('method', '')).strip().lower()
        if method not in ('referral', 'partner'):
            return jsonify({'ok': False, 'error': 'invalid_method'}), 400

        user_row = await async_query_db(
            "SELECT telegram_id, invited_by, invited_by_method FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404
        user = dict(user_row)
        if not user.get('invited_by'):
            return jsonify({'ok': False, 'error': 'no_inviter',
                            'message': 'У клиента нет пригласившего'}), 400

        old_method = (user.get('invited_by_method') or 'referral')
        await async_execute_db(
            "UPDATE users SET invited_by_method = ? WHERE telegram_id = ?",
            (method, telegram_id)
        )
        logger.info(
            f"[API] change-invite-method: клиент={telegram_id}, пригласил={user.get('invited_by')}, "
            f"{old_method} -> {method}"
        )
        return jsonify({'ok': True, 'method': method})
    except Exception as e:
        logger.error(f"Ошибка смены метода приглашения для {telegram_id}: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/toggle-partner-button', methods=['POST'])
async def api_toggle_partner_button(telegram_id: int):
    """
    Установить индивидуальную настройку показа кнопки партнёрской программы для пользователя.
    Body: { "value": "default" | "1" | "0" }
    """
    try:
        data = await request.get_json(force=True)
        value = data.get('value', '').lower()
        
        if value not in ['default', '1', '0']:
            return jsonify({'ok': False, 'error': 'invalid_value'}), 400
        
        
        # Проверяем существование пользователя
        user_row = await async_query_db(
            "SELECT telegram_id FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404
        
        # Проверяем наличие поля в таблице
        column_names = await get_table_columns_cached('users')
        has_field = 'show_partner_program_button' in column_names
        
        if not has_field:
            await async_execute_db("ALTER TABLE users ADD COLUMN show_partner_program_button TEXT DEFAULT NULL", ())
        
        # Обновляем значение
        if value == 'default':
            # Устанавливаем NULL для использования глобальной настройки
            await async_execute_db(
                "UPDATE users SET show_partner_program_button = NULL WHERE telegram_id = ?",
                (telegram_id,)
            )
        else:
            await async_execute_db(
                "UPDATE users SET show_partner_program_button = ? WHERE telegram_id = ?",
                (value, telegram_id)
            )
        
        return jsonify({
            'ok': True,
            'value': value if value != 'default' else None,
            'message': 'Настройка обновлена'
        })
        
    except Exception as e:
        logger.error(f"Ошибка обновления настройки партнёрской программы для пользователя {telegram_id}: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500

@api_bp.route('/users/<int:telegram_id>/toggle-block', methods=['POST'])
async def api_toggle_user_block(telegram_id: int):
    """
    Блокировать/разблокировать пользователя.
    Body: { action: 'block' | 'unblock' }
    """
    try:
        data = await request.get_json(force=True)
        action = data.get('action', '').lower()
        
        if action not in ['block', 'unblock']:
            return jsonify({'ok': False, 'error': 'invalid_action'}), 400

        # Получаем данные пользователя
        user_row = await async_query_db(
            "SELECT *, COALESCE(is_blocked, 0) as is_blocked FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'user_not_found'}), 404

        user = dict(user_row)
        current_is_blocked = bool(user.get('is_blocked', 0))

        # Проверяем, что действие соответствует текущему состоянию
        if action == 'block' and current_is_blocked:
            return jsonify({'ok': False, 'error': 'user_already_blocked'}), 400
        if action == 'unblock' and not current_is_blocked:
            return jsonify({'ok': False, 'error': 'user_not_blocked'}), 400

        await app_conf.load_settings()
        
        # Инициализируем Remnawave только если он используется (не блокируем блокировку, если Remnawave не настроен)
        remnawave_available = False
        try:
            await remnawave_manager_instance._ensure_initialized()
            remnawave_available = remnawave_manager_instance._sdk is not None
        except Exception as e:
            # Remnawave не настроен или недоступен - это нормально, продолжаем без него
            current_app.logger.debug(f"[API] Remnawave недоступен: {e}")

        if action == 'block':
            # БЛОКИРОВКА — только Remnawave
            remnawave_disabled = False
            remnawave_error = None
            if remnawave_available:
                rw_id = user.get('remnawave_user_id')
                if rw_id is None and user.get('xui_client_uuid'):
                    rw_id = await remnawave_manager_instance._resolve_user_id(user['xui_client_uuid'])
                if rw_id is not None:
                    try:
                        await remnawave_manager_instance._sdk.users.disable_user(int(rw_id))
                        remnawave_disabled = True
                    except Exception as e:
                        remnawave_error = str(e)

            column_names = await get_table_columns_cached('users')
            has_is_blocked = 'is_blocked' in column_names

            if not has_is_blocked:
                await async_execute_db("ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0", ())

            from web_admin.core.block_reasons import ensure_reason_block_column, normalize_block_reason
            await ensure_reason_block_column()
            reason_block = normalize_block_reason(
                data.get('reason') or data.get('reason_preset'),
                data.get('reason_custom'),
            )
            await async_execute_db(
                "UPDATE users SET is_blocked = 1, reason_block = ? WHERE telegram_id = ?",
                (reason_block or None, telegram_id),
            )
            from src import rwa_events
            rwa_events.blocked(telegram_id, reason_block)

            # Сбрасываем флаги уведомлений при блокировке
            try:
                await async_execute_db(
                    "UPDATE users SET notified_expiring = 0, notified_expired = 0 WHERE telegram_id = ?",
                    (telegram_id,)
                )
                if 'is_active' in column_names:
                    await async_execute_db("UPDATE users SET is_active = 0 WHERE telegram_id = ?", (telegram_id,))
            except Exception:
                pass

            result = {
                'ok': True,
                'action': 'blocked',
                'reason_block': reason_block,
                'remnawave_disabled': remnawave_disabled,
                'remnawave_error': remnawave_error
            }

        else:
            # РАЗБЛОКИРОВКА
            from web_admin.core.block_reasons import ensure_reason_block_column
            await ensure_reason_block_column()
            await async_execute_db(
                "UPDATE users SET is_blocked = 0, reason_block = NULL WHERE telegram_id = ?",
                (telegram_id,),
            )
            from src import rwa_events
            rwa_events.unblocked(telegram_id)

            restored = False
            restore_error = None
            if user.get('xui_client_uuid') and user.get('REDACTED_CONFIG_VALUE_end_date'):
                # Проверяем, что дата окончания в будущем
                try:
                    end_date = datetime.fromisoformat(user['REDACTED_CONFIG_VALUE_end_date'].replace('Z', '+00:00')) if isinstance(user['REDACTED_CONFIG_VALUE_end_date'], str) else user['REDACTED_CONFIG_VALUE_end_date']
                    if end_date.tzinfo is None:
                        end_date = end_date.replace(tzinfo=timezone.utc)
                    else:
                        end_date = end_date.astimezone(timezone.utc)
                    
                    now_utc = datetime.now(timezone.utc)
                    if end_date > now_utc:
                        # Восстанавливаем через grant_REDACTED_CONFIG_VALUE с 0 дней
                        # Это создаст пользователя на всех серверах с текущей датой окончания из БД
                        limit_ip = user.get('limit_ip', 0) or 0
                        restore_result = await grant_subscription(
                            user_id=telegram_id,
                            days_to_add=0,  # Не добавляем дни, просто восстанавливаем
                            limit_ip=limit_ip,
                            reset_traffic_on_renewal=False
                        )
                        
                        if restore_result:
                            restored = True
                        else:
                            restore_error = "Не удалось восстановить через grant_REDACTED_CONFIG_VALUE"
                    else:
                        restore_error = "Подписка истекла, восстановление невозможно"
                except Exception as e:
                    restore_error = f"Ошибка восстановления: {str(e)}"

            remnawave_enabled = False
            remnawave_error = None
            if remnawave_available:
                rw_id = user.get('remnawave_user_id')
                if rw_id is None and user.get('xui_client_uuid'):
                    rw_id = await remnawave_manager_instance._resolve_user_id(user['xui_client_uuid'])
                if rw_id is not None:
                    try:
                        await remnawave_manager_instance._sdk.users.enable_user(int(rw_id))
                        remnawave_enabled = True
                    except Exception as e:
                        remnawave_error = str(e)

            result = {
                'ok': True,
                'action': 'unblocked',
                'restored': restored,
                'restore_error': restore_error,
                'remnawave_enabled': remnawave_enabled,
                'remnawave_error': remnawave_error
            }

        await log_admin_action(
            action_type='block_user' if action == 'block' else 'unblock_user',
            target_type='user',
            target_id=telegram_id,
            summary='Заблокирован' if action == 'block' else 'Разблокирован',
            details={
                **{k: v for k, v in result.items() if k != 'ok'},
                **({'reason_block': reason_block} if action == 'block' else {}),
            },
            success=True,
        )
        return jsonify(result)

    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при блокировке/разблокировке пользователя: {e}\n{error_traceback}")
        return jsonify({'ok': False, 'error': str(e), 'traceback': error_traceback}), 500


@api_bp.route('/users/<int:telegram_id>/change-limit-ip', methods=['POST'])
async def api_change_limit_ip(telegram_id: int):
    """
    Изменить лимит устройств пользователя.

    Пишет users.limit_ip в БД и hwidDeviceLimit в Remnawave.

    Body: { limit_ip: int (0 = без лимита) }
    """
    try:
        data = await request.get_json(force=True)
        limit_ip = data.get('limit_ip')

        if limit_ip is None:
            return jsonify({'ok': False, 'error': 'Параметр limit_ip обязателен'}), 400

        try:
            limit_ip = int(limit_ip)
        except (ValueError, TypeError):
            return jsonify({'ok': False, 'error': 'limit_ip должен быть числом'}), 400

        if limit_ip < 0:
            return jsonify({'ok': False, 'error': 'Лимит устройств не может быть отрицательным'}), 400

        # Проверяем существование пользователя
        user_row = await async_query_db(
            "SELECT telegram_id FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404

        success, error_msg = await update_user_device_limit(
            telegram_id=telegram_id,
            limit_ip=limit_ip,
        )

        if success:
            payload = {
                'ok': True,
                'message': f'Лимит устройств изменен на {limit_ip if limit_ip > 0 else "без лимита"}',
            }
            if error_msg:
                payload['warning'] = error_msg
            return jsonify(payload)
        return jsonify({'ok': False, 'error': error_msg or 'Ошибка обновления лимита устройств'}), 500

    except Exception as e:
        logger.error(f"[API] Ошибка изменения лимита устройств для {telegram_id}: {e}", exc_info=True)
        return jsonify({'ok': False, 'error': f'Внутренняя ошибка: {str(e)}'}), 500


@api_bp.route('/users/<int:telegram_id>/change-free-renewal-status', methods=['POST'])
async def api_change_free_renewal_status(telegram_id: int):
    """
    Изменить статус доп. триала пользователя (получен/не получен).
    Body: { free_renewal_used: 0 | 1 }
    """
    try:
        
        data = await request.get_json(force=True)
        new_status = data.get('free_renewal_used')
        
        if new_status not in [0, 1]:
            return jsonify({'ok': False, 'error': 'Некорректный статус. Используйте 0 (не получен) или 1 (получен)'}), 400
        
        # Проверяем существование пользователя
        user_row = await async_query_db(
            "SELECT telegram_id, COALESCE(free_renewal_used, 0) as free_renewal_used FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        
        if not user_row:
            return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404
        
        user = dict(user_row)
        current_status = int(user.get('free_renewal_used', 0) or 0)
        
        if current_status == new_status:
            status_text = 'Получен' if new_status == 1 else 'Не получен'
            return jsonify({'ok': False, 'error': f'Статус доп. триала уже установлен на "{status_text}"'}), 400
        
        # Обновляем статус
        await async_execute_db(
            "UPDATE users SET free_renewal_used = ? WHERE telegram_id = ?",
            (new_status, telegram_id)
        )
        
        status_text = 'Получен' if new_status == 1 else 'Не получен'
        current_app.logger.info(f"[API] Статус доп. триала для пользователя {telegram_id} изменен с '{current_status}' на '{new_status}' ({status_text})")
        
        return jsonify({
            'ok': True,
            'message': f'Статус доп. триала изменен на "{status_text}"',
            'telegram_id': telegram_id,
            'old_status': current_status,
            'new_status': new_status
        })
        
    except Exception as e:
        current_app.logger.error(f"[API] Ошибка при изменении статуса доп. триала для {telegram_id}: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': f'Ошибка сервера: {str(e)}'}), 500

@api_bp.route('/users/<int:telegram_id>/change-provider', methods=['POST'])
async def api_change_provider(telegram_id: int):
    return jsonify({'ok': False, 'error': 'Провайдер подписки больше не используется (только Remnawave)'}), 410


@api_bp.route('/payment/update-status', methods=['POST'])
async def api_payment_update_status():
    """
    Изменить статус платежа.
    Body: { payment_id: str, status: str }
    """
    try:
        data = await request.get_json(force=True)
        payment_id = data.get('payment_id')
        new_status = data.get('status')
        
        if not payment_id or not new_status:
            return jsonify({'ok': False, 'error': 'payment_id и status обязательны'}), 400
        
        # Только админ может менять статус на canceled
        if new_status == 'canceled' and session.get('admin_role') != 'admin':
            return jsonify({'ok': False, 'error': 'Forbidden'}), 403
        
        # Проверяем валидность статуса
        valid_statuses = ['succeeded', 'pending', 'processing', 'failed', 'canceled', 'refunded']
        if new_status not in valid_statuses:
            return jsonify({'ok': False, 'error': f'Неверный статус. Допустимые: {", ".join(valid_statuses)}'}), 400
        
        
        # Проверяем существование платежа
        payment = await async_query_db(
            "SELECT payment_id, status FROM payments WHERE payment_id = ?",
            (payment_id,), one=True
        )
        
        if not payment:
            return jsonify({'ok': False, 'error': 'Платеж не найден'}), 404
        
        # Обновляем статус
        await async_execute_db(
            "UPDATE payments SET status = ? WHERE payment_id = ?",
            (new_status, payment_id)
        )
        
        current_app.logger.info(f"[API] Статус платежа {payment_id} изменен с '{payment['status']}' на '{new_status}'")
        if new_status == 'succeeded' and payment['status'] != 'succeeded':
            # Как при оплате через кассу: тег PAID в панели и событие для Remnawave Admin
            from src.panel_tags import schedule_mark_paid
            from src import rwa_events
            schedule_mark_paid(payment_id)
            rwa_events.payment_succeeded(payment_id)

        return jsonify({
            'ok': True,
            'message': f'Статус платежа изменен на "{new_status}"',
            'payment_id': payment_id,
            'old_status': payment['status'],
            'new_status': new_status
        })
        
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при изменении статуса платежа: {e}\n{error_traceback}")
        return jsonify({'ok': False, 'error': str(e), 'traceback': error_traceback}), 500




_DEVICES_PREVIEW_MAX = 15


@api_bp.route('/users/devices-preview', methods=['GET', 'POST'])
async def api_users_devices_preview():
    """Локальный пакет устройств для списка клиентов (до 15 telegram_id).

    Только User-Agent / HWID / модель / ОС. Не ходит в Remnawave.
    GET ?ids=1,2,3 или POST {\"ids\":[1,2,3]}.
    """
    ids: list[int] = []
    if request.method == 'POST':
        payload = await request.get_json(silent=True) or {}
        raw_ids = payload.get('ids') or []
        if isinstance(raw_ids, str):
            raw_ids = raw_ids.split(',')
        for item in raw_ids:
            try:
                ids.append(int(item))
            except (TypeError, ValueError):
                continue
    else:
        raw = (request.args.get('ids') or '').strip()
        for part in raw.replace(' ', ',').split(','):
            if not part:
                continue
            try:
                ids.append(int(part))
            except ValueError:
                continue

    seen = set()
    uniq: list[int] = []
    for tid in ids:
        if tid in seen:
            continue
        seen.add(tid)
        uniq.append(tid)
        if len(uniq) >= _DEVICES_PREVIEW_MAX:
            break

    empty_users = {str(tid): {'devices': []} for tid in uniq}
    if not uniq:
        return jsonify({'ok': True, 'users': {}})

    placeholders = ','.join('?' * len(uniq))
    rows = await async_query_db(
        f"SELECT telegram_id, xui_client_uuid, remnawave_short_uuid "
        f"FROM users WHERE telegram_id IN ({placeholders})",
        tuple(uniq),
    ) or []

    uuid_to_tids: dict[str, list[int]] = {}
    all_uuids: list[str] = []
    for row in rows:
        tid = int(row['telegram_id'])
        for key in ('xui_client_uuid', 'remnawave_short_uuid'):
            uid = (row.get(key) or '').strip()
            if not uid:
                continue
            if uid not in uuid_to_tids:
                uuid_to_tids[uid] = []
                all_uuids.append(uid)
            if tid not in uuid_to_tids[uid]:
                uuid_to_tids[uid].append(tid)

    by_uuid: dict[str, list] = {}
    if all_uuids:
        xuiweb_base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
        try:
            async with httpx.AsyncClient(timeout=6, verify=False) as client:
                resp = await client.get(f"{xuiweb_base}/devices/preview/{','.join(all_uuids)}")
            if resp.status_code != 200:
                logger.warning(f"[DEVICES-PREVIEW] xuiweb вернул {resp.status_code}")
                return jsonify({'ok': False, 'users': {}})
            payload = resp.json() or {}
            for item in payload.get('items') or []:
                uid = str(item.get('uuid') or '').strip()
                if uid:
                    by_uuid[uid] = item.get('devices') or []
        except Exception as e:
            logger.warning(f"[DEVICES-PREVIEW] xuiweb недоступен ({type(e).__name__}: {e})")
            return jsonify({'ok': False, 'users': {}})

    users = dict(empty_users)
    for uid, devices in (by_uuid or {}).items():
        tids = uuid_to_tids.get(uid) or []
        slim = []
        for d in devices or []:
            os_name = (d.get('os') or '').strip()
            os_ver = (d.get('os_version') or '').strip()
            os_full = (os_name + (' ' + os_ver if os_ver else '')).strip()
            slim.append({
                'user_agent': d.get('user_agent') or '',
                'hwid': d.get('hwid') or '',
                'model': d.get('model') or '',
                'os': os_full,
            })
        for tid in tids:
            key = str(tid)
            if key not in users:
                users[key] = {'devices': []}
            if slim:
                users[key]['devices'] = slim

    return jsonify({'ok': True, 'users': users})


@api_bp.route('/users/<int:telegram_id>/security')
async def api_user_security(telegram_id: int):
    """Данные устройств пользователя — проксируем через xuiweb /devices/{uuid}."""
    try:
        # Получаем UUID пользователя из основной БД
        user_row = await async_query_db(
            "SELECT xui_client_uuid, remnawave_short_uuid FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )

        if not user_row:
            return jsonify({'ok': True, 'devices': [], 'latest_access': None, 'message': 'Пользователь не найден'})

        uuid = (user_row.get('xui_client_uuid') or user_row.get('remnawave_short_uuid') or '').strip()
        if not uuid:
            return jsonify({'ok': True, 'devices': [], 'latest_access': None, 'message': 'UUID не найден'})

        # ── Запрос к xuiweb ───────────────────────────────────────────────────
        xuiweb_base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
        try:
            async with httpx.AsyncClient(timeout=6, verify=False) as client:
                resp = await client.get(f"{xuiweb_base}/devices/{uuid}")

            if resp.status_code == 200:
                data = resp.json()
                devices_raw = data.get('devices', [])

                formatted_devices = []
                for d in devices_raw:
                    created = d.get('created_at') or ''
                    last_acc = d.get('access_time', '')
                    formatted_devices.append({
                        'hwid':         d.get('hwid', ''),
                        'os':           d.get('os', ''),
                        'os_version':   d.get('os_version', ''),
                        'model':        d.get('model', ''),
                        'user_agent':   d.get('user_agent', ''),
                        'ip_address':   d.get('ip_address', ''),
                        'last_access':  last_acc,
                        'first_access': created or last_acc,
                        'access_count': d.get('access_count', 0),
                        'custom_name':  d.get('custom_name', ''),
                    })

                latest_access = None
                if formatted_devices:
                    f = max(
                        formatted_devices,
                        key=lambda d: d.get('last_access') or '',
                    )
                    latest_access = {
                        'ip_address':  f['ip_address'],
                        'access_time': f['last_access'],
                        'hwid':        f['hwid'],
                        'os':          f['os'],
                        'os_version':  f['os_version'],
                        'model':       f['model'],
                        'user_agent':  f['user_agent'],
                        'first_access': f.get('first_access') or f['last_access'],
                        'custom_name': f.get('custom_name', ''),
                    }

                formatted_devices.sort(
                    key=lambda d: (
                        d.get('first_access') or d.get('last_access') or '',
                        d.get('hwid') or '',
                    )
                )

                return jsonify({
                    'ok': True,
                    'devices': formatted_devices,
                    'latest_access': latest_access,
                    'uuid': uuid,
                    'source': 'xuiweb',
                })

            logger.warning(f"[SECURITY] xuiweb вернул {resp.status_code} для uuid={uuid}")

        except Exception as xuiweb_err:
            logger.warning(f"[SECURITY] xuiweb недоступен ({xuiweb_err}), fallback на devices.db")

        # ── Fallback: прямое чтение devices.db ───────────────────────────────
        try:
            from devices.database import get_devices_by_uuid, get_latest_access_by_uuid
            devices = await get_devices_by_uuid(uuid)
            latest_access = await get_latest_access_by_uuid(uuid)

            formatted_devices = [{
                'hwid':         d.get('hwid', ''),
                'os':           d.get('os', ''),
                'os_version':   d.get('os_version', ''),
                'model':        d.get('model', ''),
                'user_agent':   d.get('user_agent', ''),
                'ip_address':   d.get('ip_address', ''),
                'last_access':  d.get('last_access', ''),
                'first_access': d.get('first_access', '') or d.get('last_access', ''),
                'access_count': d.get('access_count', 0),
                'custom_name':  d.get('custom_name', ''),
            } for d in devices]

            latest_access_fmt = None
            if latest_access:
                latest_access_fmt = {
                    'ip_address':  latest_access.get('ip_address', ''),
                    'access_time': latest_access.get('access_time', ''),
                    'hwid':        latest_access.get('hwid', ''),
                    'os':          latest_access.get('os', ''),
                    'os_version':  latest_access.get('os_version', ''),
                    'model':       latest_access.get('model', ''),
                    'user_agent':  latest_access.get('user_agent', ''),
                    'first_access': latest_access.get('created_at')
                        or latest_access.get('access_time') or '',
                    'custom_name': latest_access.get('custom_name', ''),
                }

            return jsonify({
                'ok': True,
                'devices': formatted_devices,
                'latest_access': latest_access_fmt,
                'uuid': uuid,
                'source': 'db',
            })

        except Exception as db_err:
            logger.error(f"[SECURITY] Fallback на DB тоже упал: {db_err}")
            return jsonify({'ok': True, 'devices': [], 'latest_access': None,
                            'message': 'Сервис устройств недоступен'}), 200

    except Exception as e:
        logger.error(f"[SECURITY] Критическая ошибка для telegram_id={telegram_id}: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


async def _admin_trash_uuid(telegram_id: int) -> str:
    row = await async_query_db(
        "SELECT xui_client_uuid, remnawave_short_uuid FROM users WHERE telegram_id = ?",
        (telegram_id,), one=True
    )
    if not row:
        return ''
    return (row.get('xui_client_uuid') or row.get('remnawave_short_uuid') or '').strip()


@api_bp.route('/users/<int:telegram_id>/trash', methods=['GET', 'DELETE'])
async def api_user_device_trash(telegram_id: int):
    """Корзина устройств клиента: GET — список, DELETE — очистить."""
    try:
        uuid = await _admin_trash_uuid(telegram_id)
        if not uuid:
            return jsonify({'ok': False, 'error': 'UUID не найден'}), 404
        xuiweb_base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
        async with httpx.AsyncClient(timeout=6) as client:
            if request.method == 'DELETE':
                resp = await client.delete(f"{xuiweb_base}/devices/{uuid}/trash")
            else:
                resp = await client.get(f"{xuiweb_base}/devices/{uuid}/trash")
        if resp.status_code == 200:
            return jsonify(resp.json())
        return jsonify({'ok': False, 'error': f'xuiweb вернул {resp.status_code}'}), 502
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/trash/<path:hwid>', methods=['DELETE'])
async def api_user_device_trash_restore(telegram_id: int, hwid: str):
    """Восстановить устройство клиента из корзины."""
    try:
        uuid = await _admin_trash_uuid(telegram_id)
        if not uuid:
            return jsonify({'ok': False, 'error': 'UUID не найден'}), 404
        xuiweb_base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
        async with httpx.AsyncClient(timeout=6) as client:
            resp = await client.delete(f"{xuiweb_base}/devices/{uuid}/trash/{hwid}")
        if resp.status_code == 200:
            return jsonify({'ok': True})
        return jsonify({'ok': False, 'error': f'xuiweb вернул {resp.status_code}'}), resp.status_code
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/devices/<path:hwid>', methods=['DELETE'])
async def api_delete_user_device(telegram_id: int, hwid: str):
    """Удаляет устройство пользователя по HWID через xuiweb."""
    try:
        if not hwid or len(hwid) < 4 or len(hwid) > 128:
            return jsonify({'ok': False, 'error': 'Неверный HWID'}), 400

        user_row = await async_query_db(
            "SELECT xui_client_uuid, remnawave_short_uuid FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user_row:
            return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404

        uuid = (user_row.get('xui_client_uuid') or user_row.get('remnawave_short_uuid') or '').strip()
        if not uuid:
            return jsonify({'ok': False, 'error': 'UUID не найден'}), 404

        xuiweb_base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
        async with httpx.AsyncClient(timeout=6, verify=False) as client:
            resp = await client.delete(
                f"{xuiweb_base}/devices/{uuid}/{hwid}", params={'trash': 1, 'by': 'admin'}
            )

        if resp.status_code == 200:
            logger.info(f"[ADMIN] Удалено устройство hwid={hwid[:20]}... для telegram_id={telegram_id}")
            return jsonify({'ok': True})
        if resp.status_code == 404:
            return jsonify({'ok': False, 'error': 'Устройство не найдено'}), 404
        return jsonify({'ok': False, 'error': f'xuiweb вернул {resp.status_code}'}), 502

    except Exception as e:
        logger.error(f"[ADMIN] Ошибка удаления устройства для telegram_id={telegram_id}: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/keys')
async def api_user_keys(telegram_id: int):
    """Ключи подписки пользователя — проксируем через xuiweb /api/sub/{uuid}."""
    try:
        user_row = await async_query_db(
            "SELECT xui_client_uuid, remnawave_short_uuid FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )

        if not user_row:
            return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404

        uuid = (user_row.get('xui_client_uuid') or user_row.get('remnawave_short_uuid') or '').strip()
        if not uuid:
            return jsonify({'ok': False, 'error': 'UUID не найден'}), 404

        xuiweb_base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
        async with httpx.AsyncClient(timeout=8, verify=False) as client:
            resp = await client.get(
                f"{xuiweb_base}/api/sub/{uuid}",
                headers={'Accept': 'application/json'},
            )

        if resp.status_code == 404:
            return jsonify({'ok': False, 'error': 'Подписка не найдена'}), 404

        if resp.status_code != 200:
            return jsonify({'ok': False, 'error': f'xuiweb вернул {resp.status_code}'}), 502

        data = resp.json()
        return jsonify({'ok': True, **data})

    except Exception as e:
        logger.error(f"[KEYS] Ошибка для telegram_id={telegram_id}: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/users/<int:telegram_id>/text-keys', methods=['GET', 'PUT'])
async def api_user_text_keys(telegram_id: int):
    """Ручные текстовые ключи клиента. В подписку их подставляет xuiweb, не эта ручка."""
    from web_admin.core.user_text_keys import get_user_text_keys, parse_text_keys, save_user_text_keys

    user_row = await async_query_db(
        'SELECT telegram_id FROM users WHERE telegram_id = ?',
        (telegram_id,),
        one=True,
    )
    if not user_row:
        return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404

    if request.method == 'GET':
        keys = await get_user_text_keys(telegram_id)
        return jsonify({'ok': True, 'keys': keys})

    try:
        data = await request.get_json(force=True, silent=True) or {}
        saved = await save_user_text_keys(telegram_id, parse_text_keys(data.get('keys')))
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error(f"[TEXT-KEYS] telegram_id={telegram_id}: {e}")
        return jsonify({'ok': False, 'error': 'Не удалось сохранить ключи'}), 500

    await log_admin_action(
        action_type='set_user_text_keys',
        target_type='user',
        target_id=telegram_id,
        summary=f'Текстовые ключи клиента {telegram_id}: {len(saved)}',
        details={'count': len(saved)},
    )
    return jsonify({'ok': True, 'keys': saved})


@api_bp.route('/bulk-delete-users', methods=['POST'])
async def api_bulk_delete_users():
    """
    Массовое удаление пользователей из БД.
    Body: { user_ids: [int, ...] }
    Ограничение: не более 50 пользователей за раз.
    Удаляет из БД и Remnawave (если провайдер Remnawave), но НЕ удаляет с серверов 3X-UI.
    """
    # Модератор не может удалять пользователей массово
    if session.get('admin_role') == 'moderator':
        return jsonify({'error': 'Недостаточно прав. Массовое удаление доступно только администратору.'}), 403

    try:
        data = await request.get_json(force=True)
        user_ids = data.get('user_ids', [])
        
        if not user_ids or not isinstance(user_ids, list):
            return jsonify({'success': False, 'error': 'user_ids должен быть списком'}), 400
        
        if len(user_ids) > 50:
            return jsonify({'success': False, 'error': 'Можно удалить не более 50 пользователей за раз'}), 400
        
        if len(user_ids) == 0:
            return jsonify({'success': False, 'error': 'Список пользователей пуст'}), 400
        
        
        await app_conf.load_settings()
        
        deleted_count = 0
        failed_users = []
        remnawave_deleted = 0
        remnawave_failed = 0
        
        # Получаем список серверов (но не используем для удаления с 3X-UI)
        servers_row = await async_query_db("SELECT value FROM settings WHERE key = 'xui_servers'", (), one=True)
        servers = json.loads(dict(servers_row)['value']) if servers_row else []
        
        for telegram_id in user_ids:
            try:
                user = await async_query_db(
                    "SELECT *, COALESCE(REDACTED_CONFIG_VALUE_mode, 'multi') as REDACTED_CONFIG_VALUE_mode FROM users WHERE telegram_id = ?",
                    (telegram_id,), one=True
                )

                if not user:
                    failed_users.append(f"{telegram_id}: пользователь не найден")
                    continue

                user = dict(user)
                result = await purge_user_record(telegram_id, user)
                if result.get('remnawave_deleted') is True:
                    remnawave_deleted += 1
                elif result.get('remnawave_deleted') is False:
                    remnawave_failed += 1

                deleted_count += 1

            except Exception as e:
                failed_users.append(f"{telegram_id}: {str(e)}")
                current_app.logger.error(f"[BULK DELETE] Ошибка при удалении пользователя {telegram_id}: {e}")
        
        message = f'Удалено пользователей: {deleted_count}'
        if remnawave_deleted > 0:
            message += f'. Удалено из Remnawave: {remnawave_deleted}'
        if remnawave_failed > 0:
            message += f'. Ошибок удаления из Remnawave: {remnawave_failed}'
        if failed_users:
            message += f'. Ошибки: {len(failed_users)} пользователей'
        
        return jsonify({
            'success': True,
            'deleted_count': deleted_count,
            'failed_count': len(failed_users),
            'remnawave_deleted': remnawave_deleted,
            'remnawave_failed': remnawave_failed,
            'failed_users': failed_users[:10],  # Первые 10 ошибок
            'message': message
        })
        
    except Exception as e:
        current_app.logger.error(f"[BULK DELETE] Критическая ошибка массового удаления: {e}")
        current_app.logger.debug(f"[BULK DELETE] Traceback: {traceback.format_exc()}")
        return jsonify({'success': False, 'error': f'Ошибка при массовом удалении: {str(e)}'}), 500


@api_bp.route('/users/by-uuid/<path:uuid>')
async def api_user_by_uuid(uuid: str):
    """API endpoint для получения Telegram ID пользователя по UUID."""
    try:
        
        # Получаем пользователя по UUID
        user = await async_query_db(
            "SELECT telegram_id FROM users WHERE xui_client_uuid = ? AND COALESCE(is_blocked, 0) = 0",
            (uuid,), one=True
        )
        
        if not user:
            return jsonify({
                'ok': False,
                'error': 'Пользователь с таким UUID не найден'
            }), 404
        
        return jsonify({
            'ok': True,
            'telegram_id': user['telegram_id'],
            'uuid': uuid
        })
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"[API] Ошибка при получении пользователя по UUID {uuid}: {e}\n{error_traceback}")
        return jsonify({
            'ok': False,
            'error': str(e),
            'traceback': error_traceback
        }), 500


@api_bp.route('/users/<int:telegram_id>/set-email', methods=['POST'])
async def set_user_email(telegram_id: int):
    """Устанавливает/обновляет email пользователя.

    Email используется для веб-логина (magic-link), поэтому
    проверяем, что он не занят другим пользователем.
    """
    data = await request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    if email and not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
        return {'ok': False, 'error': 'Неверный формат email'}
    try:
        if email:
            existing = await async_query_db(
                "SELECT telegram_id, username, real_username FROM users "
                "WHERE LOWER(email) = ? AND telegram_id != ? LIMIT 1",
                (email, telegram_id),
                one=True,
            )
            if existing:
                other_id = existing.get('telegram_id')
                other_name = (
                    existing.get('real_username')
                    or existing.get('username')
                    or f'ID {other_id}'
                )
                return {
                    'ok': False,
                    'error': f'Email уже занят: {other_name} (ID {other_id})',
                    'conflict_telegram_id': other_id,
                }
        await async_execute_db(
            "UPDATE users SET email = ? WHERE telegram_id = ?",
            (email or None, telegram_id)
        )
        return {'ok': True}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


@api_bp.route('/users/<int:telegram_id>/send-help', methods=['POST'])
async def send_client_help(telegram_id: int):
    """Отправляет пользователю инструкцию по подключению с кнопками «Подключение»."""
    try:
        user = await async_query_db(
            "SELECT telegram_id, xui_client_uuid, remnawave_short_uuid FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True
        )
        if not user:
            return jsonify({'ok': False, 'error': 'Пользователь не найден'}), 404

        from web_admin.core.client_help_sender import send_client_help_to_user

        uuid = user.get('xui_client_uuid') or user.get('remnawave_short_uuid') or ''
        ok = await send_client_help_to_user(telegram_id, uuid=uuid or None)
        if not ok:
            return jsonify({'ok': False, 'error': 'Не удалось отправить сообщение'}), 500
        try:
            cols = await get_table_columns_cached('users')
            if 'trial_help_sent' in cols:
                await async_execute_db(
                    "UPDATE users SET trial_help_sent = 1 WHERE telegram_id = ?",
                    (telegram_id,),
                )
        except Exception:
            pass
        return jsonify({'ok': True, 'message': 'Инструкция отправлена'})

    except Exception as e:
        current_app.logger.error(f"[API] Ошибка отправки помощи пользователю {telegram_id}: {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@api_bp.route('/help-photo/upload', methods=['POST'])
async def upload_help_photo():
    """Загружает медиа-инструкцию (фото / GIF / видео): шлёт админу через бота
    для получения file_id, сохраняет в settings.help_photo_file_id и help_media_kind."""
    if session.get('admin_role') == 'moderator':
        return jsonify({'ok': False, 'error': 'Недостаточно прав.'}), 403
    return await _upload_setting_media(
        file_id_key='help_photo_file_id',
        local_key='help_photo_local',
        kind_key='help_media_kind',
        name_prefix='help',
        caption_label='-инструкция «Помощь клиенту» загружена в админке.',
    )


PAYMENT_APP_ONLY_MEDIA_KEYS = (
    'payment_app_only_file_id',
    'payment_app_only_local',
    'payment_app_only_media_kind',
)


async def _notify_bot_reload_settings() -> None:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post('REDACTED_CONFIG_VALUE/api/reload-settings')
    except Exception:
        pass


@api_bp.route('/payment-app-only-media/upload', methods=['POST'])
async def upload_payment_app_only_media():
    """Картинка для экрана «Оплата через приложение» в боте."""
    if session.get('admin_role') == 'moderator':
        return jsonify({'ok': False, 'error': 'Недостаточно прав.'}), 403
    resp = await _upload_setting_media(
        file_id_key=PAYMENT_APP_ONLY_MEDIA_KEYS[0],
        local_key=PAYMENT_APP_ONLY_MEDIA_KEYS[1],
        kind_key=PAYMENT_APP_ONLY_MEDIA_KEYS[2],
        name_prefix='payapp',
        caption_label=' для экрана «Оплата через приложение» загружено в админке.',
    )
    await _notify_bot_reload_settings()
    return resp


@api_bp.route('/payment-app-only-media/clear', methods=['POST'])
async def clear_payment_app_only_media():
    if session.get('admin_role') == 'moderator':
        return jsonify({'ok': False, 'error': 'Недостаточно прав.'}), 403
    try:
        for key in PAYMENT_APP_ONLY_MEDIA_KEYS:
            await async_execute_db(
                "INSERT INTO settings (key, value) VALUES (?, '') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key,)
            )
        await app_conf.load_settings()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Не удалось убрать медиа: {e}'}), 500
    await _notify_bot_reload_settings()
    return jsonify({'ok': True})


async def _upload_setting_media(
    *,
    file_id_key: str,
    local_key: str,
    kind_key: str,
    name_prefix: str,
    caption_label: str,
):
    """Регистрирует медиа в Telegram (через отправку админу) и пишет file_id в settings."""
    from aiogram.types import FSInputFile
    from src.telegram_bot_factory import make_aiogram_bot
    from tg_sender import async_get_bot_token
    from web_admin.routes.news import (
        _detect_kind, _sanitize_filename, _build_preview_url, _get_admin_ids_list,
        MEDIA_LIMITS,
    )
    from web_admin.core.help_config import normalize_help_media_kind

    try:
        files = await request.files
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Не удалось прочитать форму: {e}'}), 400
    f = files.get('file')
    if not f:
        return jsonify({'ok': False, 'error': 'Файл не получен (поле "file").'}), 400

    filename = f.filename or 'help.jpg'
    content_type = f.content_type or ''
    kind = _detect_kind(filename, content_type)
    if kind not in ('photo', 'animation', 'video'):
        return jsonify({
            'ok': False,
            'error': 'Доступны фото (JPG/PNG/WEBP), GIF и видео (MP4/MOV).',
        }), 400

    try:
        data = await asyncio.to_thread(f.read)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Не удалось прочитать файл: {e}'}), 400
    size = len(data) if data else 0
    if size == 0:
        return jsonify({'ok': False, 'error': 'Файл пуст.'}), 400
    max_size = MEDIA_LIMITS.get(kind, 10 * 1024 * 1024)
    if size > max_size:
        return jsonify({
            'ok': False,
            'error': f'Файл слишком большой: {size/1024/1024:.1f} МБ (лимит {max_size/1024/1024:.0f} МБ).',
        }), 400

    project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    yyyy_mm = datetime.now().strftime('%Y-%m')
    base_dir = os.path.join(project_root, 'media', 'news', 'uploads', yyyy_mm)
    try:
        os.makedirs(base_dir, exist_ok=True)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Не удалось создать папку: {e}'}), 500

    safe_name = _sanitize_filename(filename)
    final_name = f"{name_prefix}_{int(time.time() * 1000)}_{safe_name}"
    local_path = os.path.join(base_dir, final_name)
    rel_path = (yyyy_mm + '/' + final_name).replace('\\', '/')
    try:
        async with aiofiles.open(local_path, 'wb') as out:
            await out.write(data)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Не удалось записать файл: {e}'}), 500

    admin_ids = await _get_admin_ids_list()
    if not admin_ids:
        try: os.remove(local_path)
        except Exception: pass
        return jsonify({'ok': False, 'error': 'Не настроены администраторы (admin_ids).'}), 503

    bot_token = await async_get_bot_token()
    if not bot_token:
        try: os.remove(local_path)
        except Exception: pass
        return jsonify({'ok': False, 'error': 'Bot token не найден.'}), 503

    proxy_url = (app_conf.get('telegram_proxy_url') or '').strip() or None
    bot = make_aiogram_bot(bot_token, proxy_url)
    file_id = None
    last_err = None
    kind_labels = {'photo': 'Фото', 'animation': 'GIF', 'video': 'Видео'}
    upload_caption = f"🖼 {kind_labels.get(kind, 'Медиа')}{caption_label}"
    try:
        for adm in admin_ids:
            try:
                inp = FSInputFile(local_path)
                if kind == 'animation':
                    # document — оригинальный GIF без перекодирования send_animation → MP4
                    msg = await bot.send_document(adm, inp, caption=upload_caption)
                    if msg and msg.document:
                        file_id = msg.document.file_id
                        break
                elif kind == 'video':
                    msg = await bot.send_video(adm, inp, caption=upload_caption)
                    if msg and msg.video:
                        file_id = msg.video.file_id
                        break
                else:
                    msg = await bot.send_photo(adm, inp, caption=upload_caption)
                    if msg and msg.photo:
                        file_id = msg.photo[-1].file_id
                        break
            except Exception as e:
                last_err = e
                continue
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass

    if not file_id:
        try: os.remove(local_path)
        except Exception: pass
        return jsonify({
            'ok': False,
            'error': 'Не удалось зарегистрировать медиа в Telegram (бот заблокирован у админов?).',
            'detail': (str(last_err)[:300] if last_err else None),
        }), 502

    media_kind = normalize_help_media_kind(kind)
    try:
        for key, value in ((file_id_key, file_id), (local_key, rel_path), (kind_key, media_kind)):
            await async_execute_db(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value)
            )
        await app_conf.load_settings()
    except Exception as e:
        current_app.logger.error(f"[API] Не удалось сохранить media settings ({file_id_key}): {e}")
        return jsonify({'ok': False, 'error': f'Файл загружен, но не сохранён: {e}'}), 500

    return jsonify({
        'ok': True,
        'file_id': file_id,
        'media_kind': media_kind,
        'preview_url': _build_preview_url(rel_path),
    })


# --- Platega: баланс мерчанта (только администратор) ---
_PLATEGA_BALANCE_CACHE: dict = {"ts": 0.0, "data": None, "error": None}
_PLATEGA_BALANCE_TTL = 90  # секунд


def _platega_balances_usdt_only(balances: list | None) -> list:
    """В виджете показываем только USDT."""
    return [
        b for b in (balances or [])
        if str(b.get('currency') or '').strip().upper() == 'USDT'
    ]


@api_bp.route('/platega/balance', methods=['GET'])
async def api_platega_balance():
    """Балансы Platega для виджета в сайдбаре админки."""
    if session.get('admin_role') != 'admin':
        return jsonify({'ok': False, 'error': 'forbidden'}), 403

    merchant_id = (app_conf.get('platega_merchant_id') or '').strip()
    api_secret = (app_conf.get('platega_api_secret') or '').strip()
    if not merchant_id or not api_secret:
        return jsonify({'ok': False, 'error': 'Platega не настроена'}), 503

    force = (request.args.get('refresh') or '').strip().lower() in ('1', 'true', 'yes')
    now = time.time()
    cached = (
        not force
        and _PLATEGA_BALANCE_CACHE.get('data') is not None
        and (now - float(_PLATEGA_BALANCE_CACHE.get('ts') or 0)) < _PLATEGA_BALANCE_TTL
    )
    if cached:
        return jsonify({
            'ok': True,
            'balances': _platega_balances_usdt_only(_PLATEGA_BALANCE_CACHE['data']),
            'cached': True,
            'fetchedAt': _PLATEGA_BALANCE_CACHE.get('fetched_at'),
        })

    from src.pay.platega import fetch_platega_balances

    balances, err = await fetch_platega_balances(merchant_id, api_secret)
    if err:
        if _PLATEGA_BALANCE_CACHE.get('data') is not None:
            return jsonify({
                'ok': True,
                'balances': _platega_balances_usdt_only(_PLATEGA_BALANCE_CACHE['data']),
                'cached': True,
                'stale': True,
                'error': err,
                'fetchedAt': _PLATEGA_BALANCE_CACHE.get('fetched_at'),
            })
        return jsonify({'ok': False, 'error': err}), 502

    balances = _platega_balances_usdt_only(balances)
    fetched_at = datetime.now(timezone.utc).isoformat()
    _PLATEGA_BALANCE_CACHE['ts'] = now
    _PLATEGA_BALANCE_CACHE['data'] = balances
    _PLATEGA_BALANCE_CACHE['error'] = None
    _PLATEGA_BALANCE_CACHE['fetched_at'] = fetched_at

    return jsonify({
        'ok': True,
        'balances': balances,
        'cached': False,
        'fetchedAt': fetched_at,
    })


# --- Версии стека в сайдбаре ---
_STACK_VERSIONS_CACHE: dict = {"ts": 0.0, "data": None}
_STACK_VERSIONS_TTL = 45


def _app_project_version() -> str:
    try:
        from config import APP_VERSION
        return (APP_VERSION or '').strip() or 'unknown'
    except Exception:
        return 'unknown'


async def _fetch_subpage_version(url: str) -> tuple[str | None, str | None]:
    """Читает X-Subpage-Version с корня sub_page_url. 503 — норма (заглушка)."""
    base = (url or '').strip().rstrip('/')
    if not base:
        return None, 'не задан'
    target = base + '/'
    headers = {'User-Agent': 'RM-Only-Admin/versions', 'Accept': '*/*'}
    timeout = httpx.Timeout(6.0, connect=4.0)
    last_err = 'нет заголовка'
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, max_redirects=3) as client:
        for method in ('HEAD', 'GET'):
            try:
                resp = await client.request(method, target, headers=headers)
                ver = (resp.headers.get('x-subpage-version') or '').strip()
                if ver:
                    return ver, None
                last_err = f'нет заголовка ({resp.status_code})'
            except Exception:
                last_err = 'нет ответа'
    return None, last_err


def _rw_http_client(sdk):
    """Тот же httpx-клиент, что health_ping: system.client или users.client."""
    if sdk is None:
        return None
    for attr in ('system', 'users'):
        ctrl = getattr(sdk, attr, None)
        client = getattr(ctrl, 'client', None) if ctrl is not None else None
        if client is not None:
            return client
    return getattr(sdk, '_client', None)


def _rw_version_from_payload(payload) -> str | None:
    data = payload.get('response', payload) if isinstance(payload, dict) else {}
    if not isinstance(data, dict):
        return None
    ver = data.get('version') or data.get('panelVersion') or data.get('appVersion')
    ver = str(ver).strip() if ver else ''
    return ver or None


async def _fetch_remnawave_version() -> tuple[str | None, str | None]:
    mgr = remnawave_manager_instance
    getter = getattr(mgr, 'get_panel_version', None)
    if callable(getter):
        try:
            ver = await getter()
            if ver:
                return str(ver).strip(), None
        except Exception:
            pass
    try:
        await mgr._ensure_initialized()
    except Exception:
        return None, 'не настроена'
    client = _rw_http_client(getattr(mgr, '_sdk', None))
    if client is None:
        return None, 'не настроена'
    try:
        resp = await client.get('/system/metadata')
        payload = resp.json() if resp is not None else {}
        ver = _rw_version_from_payload(payload)
        if ver:
            return ver, None
        return None, 'нет version'
    except Exception:
        return None, 'недоступна'


async def _collect_stack_versions() -> dict:
    project = _app_project_version()
    try:
        row = await async_query_db("SELECT value FROM settings WHERE key = 'sub_page_url'", (), one=True)
        sub_url = str(row['value'] if row else '').strip()
    except Exception:
        sub_url = (app_conf.get('sub_page_url') or '').strip()

    sub_ver, sub_err, rw_ver, rw_err = None, None, None, None

    async def _sub():
        nonlocal sub_ver, sub_err
        sub_ver, sub_err = await _fetch_subpage_version(sub_url)

    async def _rw():
        nonlocal rw_ver, rw_err
        rw_ver, rw_err = await _fetch_remnawave_version()

    await asyncio.gather(_sub(), _rw())
    return {
        'project': project,
        'subpage': sub_ver,
        'subpage_error': sub_err,
        'remnawave': rw_ver,
        'remnawave_error': rw_err,
    }


@api_bp.route('/stack_versions', methods=['GET'])
async def api_stack_versions():
    """Версии проекта, SUBPAGE и Remnawave для виджета в сайдбаре."""
    if session.get('admin_role') != 'admin':
        return jsonify({'ok': False, 'error': 'forbidden'}), 403
    force = (request.args.get('refresh') or '').strip().lower() in ('1', 'true', 'yes')
    now = time.time()
    cached = (
        not force
        and _STACK_VERSIONS_CACHE.get('data') is not None
        and (now - float(_STACK_VERSIONS_CACHE.get('ts') or 0)) < _STACK_VERSIONS_TTL
    )
    if cached:
        payload = dict(_STACK_VERSIONS_CACHE['data'])
        payload['ok'] = True
        payload['cached'] = True
        return jsonify(payload)

    data = await _collect_stack_versions()
    _STACK_VERSIONS_CACHE['ts'] = now
    _STACK_VERSIONS_CACHE['data'] = data
    out = dict(data)
    out['ok'] = True
    out['cached'] = False
    return jsonify(out)


# --- Срок SSL доменов в шторке «Информация» ---
_SSL_CERTS_CACHE: dict = {'ts': 0.0, 'key': '', 'data': None}
_SSL_CERTS_TTL = 600


async def _load_ssl_page_urls() -> dict[str, str]:
    keys = ('connect_page_url', 'sub_page_url', 'site_url_page')
    found: dict[str, str] = {key: '' for key in keys}
    try:
        rows = await async_query_db(
            "SELECT key, value FROM settings WHERE key IN ('connect_page_url', 'sub_page_url', 'site_url_page')",
        )
        for row in rows or []:
            key = str(row['key'] if row else '')
            if key in found:
                found[key] = str(row['value'] or '').strip()
    except Exception:
        for key in keys:
            found[key] = str(app_conf.get(key) or '').strip()
    return found


async def _collect_ssl_certs() -> list[dict]:
    from web_admin.core.ssl_certs import TARGETS, WARN_DAYS, cert_days_left, days_phrase, host_port_from_url

    urls = await _load_ssl_page_urls()
    probed: dict[tuple[str, int], dict] = {}

    async def probe(host: str, port: int) -> dict:
        key = (host, port)
        if key not in probed:
            probed[key] = await asyncio.to_thread(cert_days_left, host, port)
        return probed[key]

    items = []
    pending = []
    for item_id, label, setting_key in TARGETS:
        endpoint = host_port_from_url(urls.get(setting_key, ''))
        if endpoint is None:
            items.append({
                'id': item_id,
                'label': label,
                'host': '',
                'days': None,
                'expires': None,
                'warn': False,
                'text': 'не задан',
            })
            continue
        host, port = endpoint
        pending.append((item_id, label, host, port))

    if pending:
        results = await asyncio.gather(*(probe(host, port) for _, _, host, port in pending))
        for (item_id, label, host, _port), result in zip(pending, results):
            days = result.get('days')
            error = result.get('error')
            warn = days is not None and days < WARN_DAYS
            if error:
                text = error
                warn = True
            else:
                text = days_phrase(int(days))
            items.append({
                'id': item_id,
                'label': label,
                'host': host,
                'days': days,
                'expires': result.get('expires'),
                'warn': warn,
                'text': text,
            })

    order = {item_id: idx for idx, (item_id, _, _) in enumerate(TARGETS)}
    items.sort(key=lambda row: order.get(row['id'], 99))
    return items


@api_bp.route('/ssl_certs', methods=['GET'])
async def api_ssl_certs():
    """Срок сертификата connect_page_url, sub_page_url и site_url_page."""
    if session.get('admin_role') != 'admin':
        return jsonify({'ok': False, 'error': 'forbidden'}), 403
    urls = await _load_ssl_page_urls()
    cache_key = '|'.join(urls.get(key, '') for key in ('connect_page_url', 'sub_page_url', 'site_url_page'))
    force = (request.args.get('refresh') or '').strip().lower() in ('1', 'true', 'yes')
    now = time.time()
    cached = (
        not force
        and _SSL_CERTS_CACHE.get('data') is not None
        and _SSL_CERTS_CACHE.get('key') == cache_key
        and (now - float(_SSL_CERTS_CACHE.get('ts') or 0)) < _SSL_CERTS_TTL
    )
    if cached:
        return jsonify({'ok': True, 'cached': True, 'items': _SSL_CERTS_CACHE['data']})

    items = await _collect_ssl_certs()
    _SSL_CERTS_CACHE['ts'] = now
    _SSL_CERTS_CACHE['key'] = cache_key
    _SSL_CERTS_CACHE['data'] = items
    return jsonify({'ok': True, 'cached': False, 'items': items})


