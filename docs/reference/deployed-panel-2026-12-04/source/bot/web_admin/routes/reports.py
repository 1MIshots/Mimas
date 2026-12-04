from quart import render_template, jsonify, request
from datetime import datetime, timezone
import logging
import aiosqlite
import json
import os
import sys

logger = logging.getLogger(__name__)


def _format_first_seen_utc(raw: str) -> str:
    """Человекочитаемое время первого появления устройства (UTC)."""
    if not raw:
        return '—'
    try:
        s = raw.replace('Z', '+00:00')
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime('%d.%m.%Y %H:%M') + ' UTC'
    except Exception:
        return raw[:19] if len(raw) > 19 else raw


def _short_hwid(hwid: str, front: int = 10, back: int = 6) -> str:
    h = hwid or ''
    if len(h) <= front + back + 1:
        return h
    return f'{h[:front]}…{h[-back:]}'


def _device_stats_user_display(username: str, telegram_id) -> tuple[str, bool]:
    """Подпись пользователя для отчёта и флаг «найден в users»."""
    tid = telegram_id
    if tid is None:
        return ('Не привязан к клиенту', False)
    un = (username or '').strip()
    if un:
        label = un[1:] if un.startswith('@') else un
        return (label, True)
    return (str(tid), True)


def _devices_db_check():
    """Проверка доступности devices.db. None если ок, иначе (response, status) для return."""
    try:
        from devices.config import DEVICES_DB_PATH as PARSER_DB_PATH
    except ImportError as import_err:
        logger.warning(f"Модуль парсера логов не найден: {import_err}")
        return jsonify({
            'success': False,
            'error': 'Модуль парсера логов не установлен. Убедитесь, что парсер установлен и доступен.'
        }), 404

    parser_db_path = os.path.abspath(PARSER_DB_PATH)
    if not os.path.exists(parser_db_path):
        logger.warning(f"База данных парсера не найдена: {parser_db_path}")
        return jsonify({
            'success': False,
            'error': 'База данных парсера логов не найдена. Убедитесь, что парсер установлен и запущен.'
        }), 404

    return None


# 0 = безлимит. Рост или переход в 0 — увеличение; падение или выход из 0 — уменьшение.
_DLL_INC_SQL = (
    "((c.new_limit = 0 AND c.old_limit > 0) OR (c.old_limit > 0 AND c.new_limit > c.old_limit))"
)
_DLL_DEC_SQL = (
    "((c.old_limit = 0 AND c.new_limit > 0) OR (c.new_limit > 0 AND c.old_limit > c.new_limit))"
)
_DLL_SOURCES = frozenset({'user_purchase', 'user_downgrade', 'admin'})
_DLL_PERIODS = frozenset({'today', '7d', '30d'})
_DLL_PER_PAGE = 15
_DLL_HISTORY_CAP = 8


def _dll_action_of(old_limit: int, new_limit: int) -> str:
    old_n = int(old_limit or 0)
    new_n = int(new_limit or 0)
    if old_n == new_n:
        return 'same'
    if new_n == 0 and old_n > 0:
        return 'increase'
    if old_n == 0 and new_n > 0:
        return 'decrease'
    return 'increase' if new_n > old_n else 'decrease'


def _dll_format_changed_at(raw: str) -> str:
    if not raw:
        return '—'
    try:
        s = str(raw).replace('Z', '+00:00')
        if ' ' in s and 'T' not in s:
            s = s.replace(' ', 'T', 1)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        try:
            import pytz
            dt = dt.astimezone(pytz.timezone('Europe/Moscow'))
        except Exception:
            pass
        return dt.strftime('%d.%m.%Y %H:%M')
    except Exception:
        return str(raw)[:16]


def _dll_build_filters(action: str, source: str, period: str, q: str):
    where = ['1=1']
    args: list = []
    if action == 'increase':
        where.append(_DLL_INC_SQL)
    elif action == 'decrease':
        where.append(_DLL_DEC_SQL)
    if source == 'other':
        where.append("c.source NOT IN ('user_purchase', 'user_downgrade', 'admin')")
    elif source in _DLL_SOURCES:
        where.append('c.source = ?')
        args.append(source)
    if period == 'today':
        try:
            import pytz
            start = datetime.now(pytz.timezone('Europe/Moscow')).replace(
                hour=0, minute=0, second=0, microsecond=0
            ).astimezone(timezone.utc)
        except Exception:
            start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        where.append("datetime(c.changed_at) >= datetime(?)")
        args.append(start.strftime('%Y-%m-%d %H:%M:%S'))
    elif period == '7d':
        where.append("datetime(c.changed_at) >= datetime('now', '-7 days')")
    elif period == '30d':
        where.append("datetime(c.changed_at) >= datetime('now', '-30 days')")
    q = (q or '').strip()[:64]
    if q:
        like = f"%{q.replace('%', '').replace('_', '')}%"
        where.append(
            "(CAST(c.telegram_id AS TEXT) LIKE ? "
            "OR IFNULL(u.username, '') LIKE ? "
            "OR IFNULL(u.real_username, '') LIKE ?)"
        )
        args.extend([like, like, like])
    return ' AND '.join(where), args


def attach_reports_routes(admin_bp_instance, query_db_func, execute_db_func):
    """Прикрепляет роуты для раздела Отчеты"""
    
    @admin_bp_instance.route('/reports')
    async def reports_index():
        """Главная страница раздела Отчеты"""
        return await render_template('reports_index.html')
    
    @admin_bp_instance.route('/reports/REDACTED_CONFIG_VALUE-access')
    async def reports_subscription_access():
        """Страница с последними обновлениями подписки в реальном времени"""
        return await render_template('reports_REDACTED_CONFIG_VALUE_access.html')
    
    @admin_bp_instance.route('/api/reports/REDACTED_CONFIG_VALUE-access')
    async def api_subscription_access():
        """API endpoint для получения последних записей доступа к подпискам"""
        try:
            from devices.database import get_recent_access_records
            
            limit = request.args.get('limit', 30, type=int)
            if limit > 100:
                limit = 100  # Максимум 100 записей
            
            records = await get_recent_access_records(limit=limit * 2)  # Берем больше, чтобы после фильтрации осталось достаточно
            
            # Функция для определения браузера
            def is_browser(user_agent: str) -> bool:
                """Определяет, является ли запрос от браузера"""
                if not user_agent:
                    return False
                ua_lower = user_agent.lower()
                browser_indicators = ['mozilla', 'chrome', 'safari', 'firefox', 'edge', 'opera', 'msie', 'yabrowser', 'ya-browser']
                app_indicators = [
                    'clash', 'v2ray', 'v2raytun', 'v2rayn', 'v2rayng', 'v2box', 'sing-box',
                    'shadowrocket', 'happ', 'titan', 'tutnet', 'hiddify', 'shadowsocks', 'nekoray', 'nekobox',
                    'mihomo', 'clash-verge', 'clash-meta'
                ]
                # Если есть индикаторы приложений, это не браузер
                if any(indicator in ua_lower for indicator in app_indicators):
                    return False
                # Если есть индикаторы браузера, это браузер
                return any(indicator in ua_lower for indicator in browser_indicators)
            
            # Фильтруем браузерные запросы
            filtered_records = []
            for record in records:
                user_agent = record.get('user_agent') or ''
                if not is_browser(user_agent):
                    filtered_records.append(record)
                    if len(filtered_records) >= limit:
                        break
            
            # Форматируем данные для удобного отображения
            from datetime import timezone
            try:
                import pytz
                _MSK_TZ = pytz.timezone('Europe/Moscow')
            except Exception:
                _MSK_TZ = None
            formatted_records = []
            for record in filtered_records:
                # Парсим время доступа.
                # В БД оно пишется как datetime.utcnow().isoformat() — naive UTC.
                # Считаем naive как UTC и выводим в МСК.
                try:
                    access_time = datetime.fromisoformat(record['access_time'].replace('Z', '+00:00'))
                    if access_time.tzinfo is None:
                        access_time = access_time.replace(tzinfo=timezone.utc)
                    if _MSK_TZ is not None:
                        access_time_msk = access_time.astimezone(_MSK_TZ)
                    else:
                        access_time_msk = access_time
                    access_time_str = access_time_msk.strftime('%d.%m.%Y %H:%M:%S')
                    time_ago = _format_time_ago(access_time)
                except Exception:
                    access_time_str = record['access_time']
                    time_ago = '—'
                
                formatted_records.append({
                    'id': record['id'],
                    'uuid': record['uuid'],
                    'ip_address': record['ip_address'],
                    'hwid': record['hwid'] or '—',
                    'os': record['os'] or '—',
                    'os_version': record['os_version'] or '—',
                    'model': record['model'] or '—',
                    'user_agent': record['user_agent'] or '—',
                    'access_time': access_time_str,
                    'time_ago': time_ago,
                    'method': record['method'] or '—',
                    'path': record['path'] or '—',
                    'status_code': record['status_code'] or '—',
                    'response_size': _format_bytes(record['response_size']) if record['response_size'] else '—'
                })
            
            return jsonify({
                'success': True,
                'records': formatted_records,
                'total': len(formatted_records)
            })
        except ImportError as e:
            logger.warning(f"Ошибка импорта REDACTED_CONFIG_VALUE_log_parser: {e}")
            return jsonify({
                'success': False,
                'error': 'Модуль парсера логов не доступен. Убедитесь, что парсер установлен.'
            }), 404
        except Exception as e:
            logger.error(f"Ошибка при получении записей доступа: {e}", exc_info=True)
            return jsonify({
                'success': False,
                'error': f'Ошибка при получении данных: {str(e)}'
            }), 500
    
    @admin_bp_instance.route('/reports/device-limit-violations')
    async def reports_device_limit_violations():
        """Страница с проверкой нарушителей лимита устройств"""
        return await render_template('reports_device_limit_violations.html')

    @admin_bp_instance.route('/reports/device-limit-log')
    async def reports_device_limit_log():
        """Журнал увеличений и уменьшений лимита устройств."""
        return await render_template('reports_device_limit_log.html')

    @admin_bp_instance.route('/api/reports/device-limit-log')
    async def api_device_limit_log():
        """Агрегация device_limit_changes по клиентам, 15 на страницу."""
        try:
            from web_admin.async_db import async_query_db

            action = (request.args.get('action') or '').strip().lower()
            if action not in ('increase', 'decrease'):
                action = ''
            source = (request.args.get('source') or '').strip().lower()
            if source not in _DLL_SOURCES and source != 'other':
                source = ''
            period = (request.args.get('period') or '').strip().lower()
            if period not in _DLL_PERIODS:
                period = ''
            q = (request.args.get('q') or '').strip()
            try:
                page = max(1, int(request.args.get('page') or 1))
            except (TypeError, ValueError):
                page = 1

            where_sql, args = _dll_build_filters(action, source, period, q)
            join_sql = (
                "FROM device_limit_changes c "
                "LEFT JOIN users u ON u.telegram_id = c.telegram_id "
                f"WHERE {where_sql}"
            )

            stats_row = await async_query_db(
                f"""
                SELECT
                    COUNT(*) AS events,
                    COUNT(DISTINCT c.telegram_id) AS clients,
                    SUM(CASE WHEN {_DLL_INC_SQL} THEN 1 ELSE 0 END) AS increases,
                    SUM(CASE WHEN {_DLL_DEC_SQL} THEN 1 ELSE 0 END) AS decreases,
                    SUM(CASE WHEN c.source = 'admin' THEN 1 ELSE 0 END) AS admin_events,
                    SUM(CASE WHEN c.source = 'user_purchase' THEN 1 ELSE 0 END) AS purchase_events,
                    SUM(CASE WHEN c.source = 'user_downgrade' THEN 1 ELSE 0 END) AS downgrade_events
                {join_sql}
                """,
                tuple(args),
                one=True,
            )
            stats_row = dict(stats_row or {})
            total_clients = int(stats_row.get('clients') or 0)
            pages = max(1, (total_clients + _DLL_PER_PAGE - 1) // _DLL_PER_PAGE) if total_clients else 1
            if page > pages:
                page = pages
            offset = (page - 1) * _DLL_PER_PAGE

            client_rows = await async_query_db(
                f"""
                SELECT
                    c.telegram_id AS telegram_id,
                    COUNT(*) AS events,
                    SUM(CASE WHEN {_DLL_INC_SQL} THEN 1 ELSE 0 END) AS increases,
                    SUM(CASE WHEN {_DLL_DEC_SQL} THEN 1 ELSE 0 END) AS decreases,
                    MAX(c.id) AS last_id,
                    MAX(u.username) AS username,
                    MAX(u.real_username) AS real_username,
                    MAX(u.limit_ip) AS current_limit
                {join_sql}
                GROUP BY c.telegram_id
                ORDER BY last_id DESC
                LIMIT ? OFFSET ?
                """,
                tuple(args) + (_DLL_PER_PAGE, offset),
            ) or []

            ids = [int(r['telegram_id']) for r in client_rows if r.get('telegram_id') is not None]
            last_by_id: dict = {}
            history_by_id: dict[int, list] = {tid: [] for tid in ids}
            if ids:
                placeholders = ','.join('?' * len(ids))
                last_ids = [int(r['last_id']) for r in client_rows if r.get('last_id') is not None]
                if last_ids:
                    last_ph = ','.join('?' * len(last_ids))
                    last_rows = await async_query_db(
                        f"SELECT id, telegram_id, old_limit, new_limit, source, payment_id, reason, changed_at "
                        f"FROM device_limit_changes WHERE id IN ({last_ph})",
                        tuple(last_ids),
                    ) or []
                    for row in last_rows:
                        last_by_id[int(row['telegram_id'])] = dict(row)

                hist_rows = await async_query_db(
                    f"""
                    SELECT c.id, c.telegram_id, c.old_limit, c.new_limit, c.source,
                           c.payment_id, c.reason, c.changed_at
                    {join_sql} AND c.telegram_id IN ({placeholders})
                    ORDER BY c.id DESC
                    """,
                    tuple(args) + tuple(ids),
                ) or []
                for row in hist_rows:
                    tid = int(row['telegram_id'])
                    bucket = history_by_id.get(tid)
                    if bucket is None or len(bucket) >= _DLL_HISTORY_CAP:
                        continue
                    bucket.append(dict(row))

            def _event_payload(ev: dict) -> dict:
                old_n = int(ev.get('old_limit') or 0)
                new_n = int(ev.get('new_limit') or 0)
                return {
                    'id': ev.get('id'),
                    'old_limit': old_n,
                    'new_limit': new_n,
                    'action': _dll_action_of(old_n, new_n),
                    'source': ev.get('source') or '',
                    'payment_id': ev.get('payment_id') or '',
                    'reason': ev.get('reason') or '',
                    'changed_at': _dll_format_changed_at(ev.get('changed_at') or ''),
                }

            clients = []
            for row in client_rows:
                tid = int(row['telegram_id'])
                last = last_by_id.get(tid) or {}
                uname = (row.get('username') or '').strip()
                real = (row.get('real_username') or '').strip()
                if real.startswith('@'):
                    real = real[1:]
                display = uname or (f'@{real}' if real else str(tid))
                last_old = int(last.get('old_limit') or 0)
                last_new = int(last.get('new_limit') or 0)
                clients.append({
                    'telegram_id': tid,
                    'username': display,
                    'current_limit': int(row.get('current_limit') or 0),
                    'events': int(row.get('events') or 0),
                    'increases': int(row.get('increases') or 0),
                    'decreases': int(row.get('decreases') or 0),
                    'last': _event_payload(last) if last else None,
                    'last_action': _dll_action_of(last_old, last_new) if last else '',
                    'history': [_event_payload(ev) for ev in history_by_id.get(tid) or []],
                })

            return jsonify({
                'success': True,
                'page': page,
                'per_page': _DLL_PER_PAGE,
                'pages': pages,
                'total_clients': total_clients,
                'stats': {
                    'clients': total_clients,
                    'events': int(stats_row.get('events') or 0),
                    'increases': int(stats_row.get('increases') or 0),
                    'decreases': int(stats_row.get('decreases') or 0),
                    'admin': int(stats_row.get('admin_events') or 0),
                    'purchase': int(stats_row.get('purchase_events') or 0),
                    'downgrade': int(stats_row.get('downgrade_events') or 0),
                },
                'clients': clients,
            })
        except Exception as e:
            logger.error(f"[DEVICE-LIMIT-LOG] {e}", exc_info=True)
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/reports/hwid-search')
    async def reports_hwid_search():
        """Поиск клиентов по HWID в devices.db"""
        return await render_template('reports_hwid_search.html')

    @admin_bp_instance.route('/api/reports/search-hwid')
    async def api_search_hwid():
        """API: все клиенты с указанным HWID (включая удалённых из users)."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            hwid = (request.args.get('hwid') or '').strip()
            if not hwid:
                return jsonify({'success': False, 'error': 'Укажите HWID для поиска'}), 400
            if len(hwid) < 4:
                return jsonify({'success': False, 'error': 'HWID слишком короткий (минимум 4 символа)'}), 400

            from devices.database import search_clients_by_hwid
            from web_admin.async_db import async_query_db, get_table_columns_cached

            raw_clients = await search_clients_by_hwid(hwid)
            if not raw_clients:
                return jsonify({
                    'success': True,
                    'hwid_query': hwid,
                    'clients': [],
                    'total': 0,
                    'partial_match': False,
                })

            matched_hwid = raw_clients[0].get('hwid') or hwid
            partial_match = matched_hwid.strip() != hwid.strip()

            uuids = {c['uuid'] for c in raw_clients if c.get('uuid')}
            users_by_uuid: dict = {}
            if uuids:
                column_names = await get_table_columns_cached('users')
                has_is_blocked = 'is_blocked' in column_names
                blocked_col = ', COALESCE(is_blocked, 0) AS is_blocked' if has_is_blocked else ', 0 AS is_blocked'
                placeholders = ','.join(['?'] * len(uuids))
                users_data = await async_query_db(
                    f"""SELECT telegram_id, username, xui_client_email, limit_ip,
                               REDACTED_CONFIG_VALUE_end_date, xui_client_uuid, is_trial_used
                               {blocked_col}
                        FROM users WHERE xui_client_uuid IN ({placeholders})""",
                    tuple(uuids),
                )
                if users_data and isinstance(users_data, list):
                    for user in users_data:
                        if not isinstance(user, dict):
                            user = dict(user)
                        uuid_key = user.get('xui_client_uuid')
                        if uuid_key:
                            users_by_uuid[uuid_key] = user

            clients_out = []
            for client in raw_clients:
                uuid = client.get('uuid')
                user_data = users_by_uuid.get(uuid) if uuid else None
                if user_data:
                    clients_out.append({
                        **client,
                        'telegram_id': user_data.get('telegram_id'),
                        'username': user_data.get('username'),
                        'email': user_data.get('xui_client_email'),
                        'limit_ip': user_data.get('limit_ip'),
                        'REDACTED_CONFIG_VALUE_end_date': user_data.get('REDACTED_CONFIG_VALUE_end_date'),
                        'is_trial': bool(user_data.get('is_trial_used')),
                        'is_blocked': bool(user_data.get('is_blocked', 0)),
                        'in_users': True,
                        'status_label': None,
                    })
                else:
                    clients_out.append({
                        **client,
                        'telegram_id': None,
                        'username': None,
                        'email': None,
                        'limit_ip': None,
                        'REDACTED_CONFIG_VALUE_end_date': None,
                        'is_trial': False,
                        'is_blocked': False,
                        'in_users': False,
                        'status_label': 'Удалён',
                    })

            return jsonify({
                'success': True,
                'hwid_query': hwid,
                'hwid_matched': matched_hwid,
                'partial_match': partial_match,
                'clients': clients_out,
                'total': len(clients_out),
            })
        except ImportError as import_err:
            logger.warning(f"Ошибка импорта модуля парсера: {import_err}")
            return jsonify({
                'success': False,
                'error': 'Модуль парсера логов не установлен.',
            }), 404
        except Exception as e:
            import traceback
            logger.error(f"Ошибка поиска по HWID: {e}\n{traceback.format_exc()}")
            return jsonify({
                'success': False,
                'error': f'Ошибка поиска: {str(e)}',
            }), 500
    
    @admin_bp_instance.route('/api/reports/check-device-violations', methods=['POST'])
    async def api_check_device_violations():
        """API endpoint для проверки нарушителей лимита устройств"""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import get_device_violations
            from web_admin.async_db import async_query_db, get_table_columns_cached
            
            # Получаем данные из базы парсера (без списка HWID для скорости)
            violations_data = await get_device_violations(include_hwid_list=False)
            
            if not violations_data or not isinstance(violations_data, list):
                return jsonify({
                    'success': True,
                    'violations': [],
                    'message': 'Нарушителей не найдено'
                })
            
            # Оптимизация: получаем всех пользователей одним запросом (избегаем N+1 проблемы)
            # Убеждаемся, что violations_data содержит словари
            uuids = []
            for v in violations_data:
                if isinstance(v, dict):
                    uuid_val = v.get('uuid')
                    if uuid_val:
                        uuids.append(uuid_val)
                else:
                    # Если это Row объект, преобразуем в словарь
                    v_dict = dict(v)
                    uuid_val = v_dict.get('uuid')
                    if uuid_val:
                        uuids.append(uuid_val)
            
            if not uuids:
                return jsonify({
                    'success': True,
                    'violations': [],
                    'message': 'Нарушителей не найдено'
                })
            
            placeholders = ','.join(['?'] * len(uuids))
            column_names = await get_table_columns_cached('users')
            has_is_blocked = 'is_blocked' in column_names
            blocked_col = ', COALESCE(is_blocked, 0) AS is_blocked' if has_is_blocked else ', 0 AS is_blocked'

            users_data = await async_query_db(
                f"""SELECT telegram_id, username, xui_client_email, limit_ip,
                           REDACTED_CONFIG_VALUE_end_date, xui_client_uuid {blocked_col}
                    FROM users WHERE xui_client_uuid IN ({placeholders})""",
                tuple(uuids)
            )
            
            # Создаем словарь для быстрого поиска пользователей по UUID
            # async_query_db возвращает список словарей
            users_by_uuid = {}
            if users_data and isinstance(users_data, list):
                for user in users_data:
                    # Преобразуем в словарь, если это еще не словарь
                    if not isinstance(user, dict):
                        user = dict(user)
                    uuid_key = user.get('xui_client_uuid')
                    if uuid_key:
                        users_by_uuid[uuid_key] = user
            
            # Получаем информацию о пользователях из основной БД
            violations_with_users = []
            
            for violation in violations_data:
                # Убеждаемся, что violation - это словарь
                if not isinstance(violation, dict):
                    violation = dict(violation)
                
                uuid = violation.get('uuid')
                if not uuid:
                    continue
                
                # Ищем пользователя в словаре (O(1) вместо запроса к БД)
                user_data = users_by_uuid.get(uuid)
                
                if user_data:
                    # Заблокированные не учитываем
                    if bool(user_data.get('is_blocked', 0)):
                        continue

                    limit_ip = user_data.get('limit_ip', 0) or 0
                    device_count = violation['device_count']
                    
                    # Пропускаем записи без устройств
                    if device_count == 0:
                        continue
                    
                    # Проверяем, превышен ли лимит (только если лимит установлен и превышен)
                    if limit_ip > 0 and device_count > limit_ip:
                        # Получаем список HWID только для нарушителей (ленивая загрузка)
                        from devices.database import get_hwid_list_for_uuid
                        try:
                            hwid_list = await get_hwid_list_for_uuid(uuid)
                            # Убеждаемся, что это список
                            if not isinstance(hwid_list, list):
                                hwid_list = []
                            logger.debug(f"Получено {len(hwid_list)} HWID для UUID {uuid}, device_count={device_count}")
                        except Exception as e:
                            logger.error(f"Ошибка получения HWID для UUID {uuid}: {e}")
                            hwid_list = []
                        
                        violation_info = {
                            'uuid': uuid,
                            'telegram_id': user_data.get('telegram_id'),
                            'username': user_data.get('username', 'N/A'),
                            'email': user_data.get('xui_client_email', 'N/A'),
                            'limit_ip': limit_ip,
                            'device_count': device_count,
                            'excess_count': device_count - limit_ip,
                            'hwid_list': hwid_list if isinstance(hwid_list, list) else [],
                            'first_access': violation.get('first_access'),
                            'last_access': violation.get('last_access'),
                            'REDACTED_CONFIG_VALUE_end_date': user_data.get('REDACTED_CONFIG_VALUE_end_date')
                        }
                        violations_with_users.append(violation_info)
            
            # Сортируем по количеству превышения (от большего к меньшему)
            violations_with_users.sort(key=lambda x: x['excess_count'], reverse=True)
            
            return jsonify({
                'success': True,
                'violations': violations_with_users,
                'total': len(violations_with_users)
            })
            
        except FileNotFoundError:
            return jsonify({
                'success': False,
                'error': 'База данных парсера логов не найдена. Убедитесь, что парсер установлен и запущен.'
            }), 404
        except ImportError as import_err:
            logger.warning(f"Ошибка импорта модуля парсера: {import_err}")
            return jsonify({
                'success': False,
                'error': 'Модуль парсера логов не установлен. Убедитесь, что парсер установлен и доступен.'
            }), 404
        except Exception as e:
            import traceback
            error_traceback = traceback.format_exc()
            logger.error(f"Ошибка при проверке нарушителей лимита устройств: {e}\n{error_traceback}")
            return jsonify({
                'success': False,
                'error': f'Ошибка при проверке: {str(e)}'
            }), 500

    # ⚠️ ОПАСНЫЕ ОПЕРАЦИИ
    # Дубликаты HWID перенесены в /reports/hwid-control (HWID Control).

    # Эндпоинт безвозвратно стирает таблицу REDACTED_CONFIG_VALUE_access в devices.db
    # (логи доступа по HWID, на которых строится отчёт о нарушениях лимита).
    @admin_bp_instance.route('/api/reports/clear-REDACTED_CONFIG_VALUE-access-db', methods=['POST'])
    async def api_clear_subscription_access_db():
        """API endpoint для полной очистки базы данных REDACTED_CONFIG_VALUE_access.db"""
        try:
            try:
                from devices.database import get_db_connection
                from devices.config import DEVICES_DB_PATH as PARSER_DB_PATH
            except ImportError as import_err:
                logger.warning(f"Модуль парсера логов не найден: {import_err}")
                return jsonify({
                    'success': False,
                    'error': 'Модуль парсера логов не установлен. Убедитесь, что парсер установлен и доступен.'
                }), 404
            
            import os
            
            # Проверяем существование базы парсера
            parser_db_path = os.path.abspath(PARSER_DB_PATH)
            if not os.path.exists(parser_db_path):
                logger.warning(f"База данных парсера не найдена: {parser_db_path}")
                return jsonify({
                    'success': False,
                    'error': 'База данных парсера логов не найдена. Убедитесь, что парсер установлен и запущен.'
                }), 404
            
            # Получаем количество записей перед удалением
            async with get_db_connection() as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute('SELECT COUNT(*) as count FROM REDACTED_CONFIG_VALUE_access')
                count_row = await cursor.fetchone()
                deleted_count = count_row['count'] if count_row else 0
                
                # Удаляем все записи
                await db.execute('DELETE FROM REDACTED_CONFIG_VALUE_access')
                await db.commit()
            
            logger.info(f"[REPORTS] База данных REDACTED_CONFIG_VALUE_access.db очищена. Удалено записей: {deleted_count}")
            
            return jsonify({
                'success': True,
                'deleted_count': deleted_count,
                'message': f'База данных успешно очищена. Удалено записей: {deleted_count}'
            })
            
        except ImportError as import_err:
            logger.warning(f"Ошибка импорта модуля парсера: {import_err}")
            return jsonify({
                'success': False,
                'error': 'Модуль парсера логов не установлен. Убедитесь, что парсер установлен и доступен.'
            }), 404
        except Exception as e:
            import traceback
            error_traceback = traceback.format_exc()
            logger.error(f"Ошибка при очистке базы данных REDACTED_CONFIG_VALUE_access.db: {e}\n{error_traceback}")
            return jsonify({
                'success': False,
                'error': f'Ошибка при очистке: {str(e)}'
            }), 500


    @admin_bp_instance.route('/reports/device-stats')
    async def reports_device_stats():
        """Страница статистики устройств: ОС и приложения"""
        return await render_template('reports_device_stats.html')

    @admin_bp_instance.route('/api/reports/device-stats')
    async def api_device_stats():
        """JSON-данные для статистики устройств"""
        try:
            from devices.database import (
                get_device_stats,
                count_new_vpn_devices_first_seen_today,
                count_stale_active_subscription_users,
            )

            stats = await get_device_stats()
            today_new = await count_new_vpn_devices_first_seen_today()
            stale_stats = await count_stale_active_subscription_users(stale_hours=24)
            return jsonify({
                'success': True,
                **stats,
                'today_new_devices': today_new,
                **stale_stats,
            })
        except ImportError:
            return jsonify({'success': False, 'error': 'Модуль devices недоступен'}), 404
        except Exception as e:
            logger.error(f"[REPORTS] Ошибка статистики устройств: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/device-stats/today-new-devices')
    async def api_device_stats_today_new_devices():
        """Новые VPN-устройства (HWID) за календарные сутки UTC с пагинацией."""
        try:
            from devices.database import (
                get_new_vpn_devices_first_seen_today_paginated,
                classify_subscription_user_agent,
            )
            import db_helpers

            page = request.args.get('page', 1, type=int) or 1
            per_page = request.args.get('per_page', 20, type=int) or 20

            batch = await get_new_vpn_devices_first_seen_today_paginated(
                page=max(1, page),
                per_page=max(1, min(per_page, 100)),
            )
            uuids = [it['uuid'] for it in batch['items'] if it.get('uuid')]
            users_map = await db_helpers.get_users_by_subscription_uuids(uuids)

            items_out = []
            for it in batch['items']:
                uid = it.get('uuid') or ''
                uinfo = users_map.get(uid) if uid else None
                tid = uinfo['telegram_id'] if uinfo else None
                uname = uinfo['username'] if uinfo else ''
                label, resolved = _device_stats_user_display(uname, tid)

                app_name = classify_subscription_user_agent(it.get('user_agent') or '')
                first_raw = it.get('first_seen_raw') or ''
                items_out.append({
                    'first_seen_raw': first_raw,
                    'first_seen_display': _format_first_seen_utc(first_raw),
                    'uuid': uid,
                    'uuid_short': (uid[:8] + '…') if len(uid) > 10 else uid,
                    'hwid': it.get('hwid') or '',
                    'hwid_short': _short_hwid(it.get('hwid') or ''),
                    'os': it.get('os') or '',
                    'os_version': it.get('os_version') or '',
                    'model': it.get('model') or '',
                    'user_agent': it.get('user_agent') or '',
                    'app_name': app_name,
                    'ip_address': it.get('ip_address') or '',
                    'telegram_id': tid,
                    'username': uname,
                    'user_display': label,
                    'user_resolved': resolved,
                    'access_count': it.get('access_count') or 1,
                })

            return jsonify({
                'success': True,
                'total': batch['total'],
                'page': batch['page'],
                'per_page': batch['per_page'],
                'pages': batch['pages'],
                'items': items_out,
                'day_note': 'Только устройства, впервые зарегистрированные сегодня (UTC), по полю created_at — не по последнему обновлению подписки. VPN-клиенты с HWID.',
            })
        except ImportError:
            return jsonify({'success': False, 'error': 'Модуль devices недоступен'}), 404
        except Exception as e:
            logger.error(f"[REPORTS] Ошибка списка новых устройств за сегодня: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/device-stats/stale-REDACTED_CONFIG_VALUEs')
    async def api_device_stats_stale_subscriptions():
        """Активные клиенты без обновления текстовой подписки дольше порога (VPN-обращения)."""
        try:
            from devices.database import get_stale_active_subscription_users_paginated

            page = request.args.get('page', 1, type=int) or 1
            per_page = request.args.get('per_page', 20, type=int) or 20
            stale_hours = request.args.get('hours', 24, type=int) or 24

            batch = await get_stale_active_subscription_users_paginated(
                page=max(1, page),
                per_page=max(1, min(per_page, 100)),
                stale_hours=max(1, min(stale_hours, 24 * 30)),
            )

            items_out = []
            for it in batch['items']:
                tid = it.get('telegram_id')
                uname = it.get('username') or ''
                label, resolved = _device_stats_user_display(uname, tid)
                last_raw = it.get('last_access_raw') or ''
                if it.get('never_accessed'):
                    last_display = 'нет обращений'
                    time_ago = '—'
                else:
                    last_display = _format_first_seen_utc(last_raw)
                    dt = None
                    try:
                        s = last_raw.replace('Z', '+00:00')
                        dt = datetime.fromisoformat(s)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                    except Exception:
                        pass
                    time_ago = _format_time_ago(dt) if dt else '—'

                items_out.append({
                    'uuid': it.get('uuid') or '',
                    'uuid_short': ((it.get('uuid') or '')[:8] + '…') if len(it.get('uuid') or '') > 10 else (it.get('uuid') or ''),
                    'telegram_id': tid,
                    'username': uname,
                    'user_display': label,
                    'user_resolved': resolved,
                    'last_access_raw': last_raw,
                    'last_access_display': last_display,
                    'time_ago': time_ago,
                    'never_accessed': bool(it.get('never_accessed')),
                    'REDACTED_CONFIG_VALUE_end_date': it.get('REDACTED_CONFIG_VALUE_end_date') or '',
                })

            hours = batch.get('stale_hours', 24)
            return jsonify({
                'success': True,
                'total': batch['total'],
                'page': batch['page'],
                'per_page': batch['per_page'],
                'pages': batch['pages'],
                'stale_hours': hours,
                'active_REDACTED_CONFIG_VALUE_users': batch.get('active_REDACTED_CONFIG_VALUE_users', 0),
                'items': items_out,
                'day_note': (
                    f'Только активные подписки без VPN-обновления подписки более {hours} ч. '
                    f'(по последнему access_time в журнале устройств).'
                ),
            })
        except ImportError:
            return jsonify({'success': False, 'error': 'Модуль devices недоступен'}), 404
        except Exception as e:
            logger.error(f"[REPORTS] Ошибка списка устаревших подписок: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/reports/hwid-control')
    async def reports_hwid_control():
        """HWID Control: ручная проверка мультиаккаунтов и blocklist."""
        from web_admin.core.hwid_control_scanner import (
            get_hwid_control_task_status,
            load_hwid_control_task_settings,
        )
        from web_admin.core.trial_hwid_abuse import load_trial_hwid_abuse_settings
        task_settings = await load_hwid_control_task_settings()
        task_status = get_hwid_control_task_status()
        trial_abuse_settings = await load_trial_hwid_abuse_settings()
        return await render_template(
            'reports_hwid_control.html',
            task_settings=task_settings,
            task_status=task_status,
            trial_abuse_settings=trial_abuse_settings,
        )

    def _hwid_control_actor() -> str:
        from quart import session
        return str(session.get('admin_user_id') or 'admin')

    async def _hwid_control_resolve_accounts(hwid: str) -> list:
        """Снимок аккаунтов с этим HWID (devices.db + users) для журнала."""
        from devices.database import search_clients_by_hwid
        from web_admin.async_db import async_query_db, get_table_columns_cached

        rows = await search_clients_by_hwid(hwid)
        if not rows:
            return []

        uuids = {r.get('uuid') for r in rows if r.get('uuid')}
        users_by_uuid = {}
        if uuids:
            column_names = await get_table_columns_cached('users')
            has_is_blocked = 'is_blocked' in column_names
            blocked_col = ', COALESCE(is_blocked, 0) AS is_blocked' if has_is_blocked else ', 0 AS is_blocked'
            placeholders = ','.join(['?'] * len(uuids))
            users_data = await async_query_db(
                f"""SELECT telegram_id, username, xui_client_email, xui_client_uuid,
                           is_trial_used {blocked_col}
                    FROM users WHERE xui_client_uuid IN ({placeholders})""",
                tuple(uuids),
            ) or []
            for user in users_data:
                if not isinstance(user, dict):
                    user = dict(user)
                uk = user.get('xui_client_uuid')
                if uk:
                    users_by_uuid[uk] = user

        accounts = []
        for r in rows:
            uuid = r.get('uuid') or ''
            u = users_by_uuid.get(uuid) or {}
            accounts.append({
                'uuid': uuid,
                'telegram_id': u.get('telegram_id'),
                'username': u.get('username') or '',
                'email': u.get('xui_client_email') or '',
                'is_trial': bool(u.get('is_trial_used')),
                'is_blocked': bool(u.get('is_blocked', 0)),
                'in_users': bool(u),
                'os': r.get('os') or '',
                'model': r.get('model') or '',
                'last_access': r.get('last_access') or '',
                'total_accesses': int(r.get('total_accesses') or 0),
            })
        return accounts

    @admin_bp_instance.route('/api/reports/hwid-control/scan', methods=['POST'])
    async def api_hwid_control_scan():
        """Ручная проверка: один HWID на N аккаунтов."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import (
                get_hwids_multi_accounts,
                get_blocked_hwid_set,
                init_database,
            )
            from web_admin.async_db import async_query_db, get_table_columns_cached

            from web_admin.core.hwid_control_accounts import (
                enrich_hwid_clients,
                hwid_has_active_account,
                is_hwid_violation,
                normalize_hwid_scan_params,
            )

            await init_database()

            payload = await request.get_json(silent=True) or {}
            min_accounts, tolerance, threshold = normalize_hwid_scan_params(
                payload.get('min_accounts', 2),
                payload.get('tolerance', 1.5),
            )

            payment_filter = (payload.get('payment_filter') or 'all').strip()
            if payment_filter not in ('all', 'no_payment', 'paid_only'):
                payment_filter = 'all'
            include_blocked = bool(payload.get('include_blocked', False))

            multi_data = await get_hwids_multi_accounts(min_accounts)
            if not multi_data:
                return jsonify({
                    'success': True,
                    'items': [],
                    'total': 0,
                    'min_accounts': min_accounts,
                    'tolerance': tolerance,
                    'threshold': round(threshold, 2),
                    'payment_filter': payment_filter,
                    'include_blocked': include_blocked,
                })

            uuids = set()
            hwid_keys = []
            for item in multi_data:
                hwid_keys.append(item.get('hwid'))
                for client in item.get('clients') or []:
                    uuid_val = client.get('uuid')
                    if uuid_val:
                        uuids.add(uuid_val)

            blocked_set = await get_blocked_hwid_set([h for h in hwid_keys if h])

            column_names = await get_table_columns_cached('users')
            has_is_blocked = 'is_blocked' in column_names
            blocked_col = ', COALESCE(is_blocked, 0) AS is_blocked' if has_is_blocked else ', 0 AS is_blocked'

            users_by_uuid = {}
            if uuids:
                placeholders = ','.join(['?'] * len(uuids))
                users_data = await async_query_db(
                    f"""SELECT telegram_id, username, xui_client_email, limit_ip,
                               REDACTED_CONFIG_VALUE_end_date, xui_client_uuid, is_trial_used
                               {blocked_col}
                        FROM users WHERE xui_client_uuid IN ({placeholders})""",
                    tuple(uuids),
                )
                if users_data and isinstance(users_data, list):
                    for user in users_data:
                        if not isinstance(user, dict):
                            user = dict(user)
                        uuid_key = user.get('xui_client_uuid')
                        if uuid_key:
                            users_by_uuid[uuid_key] = user

            telegram_ids = {
                int(u['telegram_id'])
                for u in users_by_uuid.values()
                if u.get('telegram_id') is not None
                and (include_blocked or not bool(u.get('is_blocked', 0)))
            }
            paid_telegram_ids: set[int] = set()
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

            enriched = []

            for item in multi_data:
                hwid_val = item.get('hwid')
                clients_out = enrich_hwid_clients(
                    item.get('clients') or [],
                    users_by_uuid,
                    paid_telegram_ids,
                    include_blocked=include_blocked,
                    include_orphans=False,
                    extra_user_fields={
                        'limit_ip': 'limit_ip',
                        'REDACTED_CONFIG_VALUE_end_date': 'REDACTED_CONFIG_VALUE_end_date',
                    },
                )
                trial_count = sum(1 for c in clients_out if c.get('is_trial'))

                if not hwid_has_active_account(clients_out):
                    continue
                if not is_hwid_violation(len(clients_out), min_accounts, tolerance):
                    continue

                has_any_payment = any(c.get('has_payment') for c in clients_out)
                if payment_filter == 'no_payment' and has_any_payment:
                    continue
                if payment_filter == 'paid_only' and not has_any_payment:
                    continue

                unpaid_count = sum(1 for c in clients_out if not c.get('has_payment'))
                hwid_norm = str(hwid_val or '').strip().lower()
                enriched.append({
                    'hwid': hwid_val,
                    'client_count': len(clients_out),
                    'trial_count': trial_count,
                    'unpaid_count': unpaid_count,
                    'has_any_payment': has_any_payment,
                    'is_hwid_blocked': hwid_norm in blocked_set,
                    'clients': clients_out,
                })

            enriched.sort(key=lambda x: (x.get('client_count') or 0, x.get('trial_count') or 0), reverse=True)

            return jsonify({
                'success': True,
                'items': enriched,
                'total': len(enriched),
                'min_accounts': min_accounts,
                'tolerance': tolerance,
                'threshold': round(threshold, 2),
                'payment_filter': payment_filter,
                'include_blocked': include_blocked,
            })
        except Exception as e:
            import traceback
            logger.error(f"HWID Control scan error: {e}\n{traceback.format_exc()}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/blocklist')
    async def api_hwid_control_blocklist():
        """Список заблокированных HWID (со снимком аккаунтов; если пуст — подтягиваем live)."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import list_hwid_blocklist, init_database
            await init_database()

            search = (request.args.get('search') or '').strip()
            limit = request.args.get('limit', 200, type=int) or 200

            items = await list_hwid_blocklist(
                search=search,
                limit=limit,
            )
            # Старые записи без снимка — дополняем текущими аккаунтами из devices.db
            for it in items:
                if not it.get('accounts'):
                    try:
                        acc = await _hwid_control_resolve_accounts(it.get('hwid') or '')
                        it['accounts'] = acc
                        it['accounts_count'] = len(acc)
                    except Exception:
                        pass
            return jsonify({
                'success': True,
                'items': items,
                'total': len(items),
            })
        except Exception as e:
            logger.error(f"HWID blocklist list error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/blocklist/log')
    async def api_hwid_control_blocklist_log():
        """Журнал block / unblock с поиском по HWID и клиентам."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import get_hwid_blocklist_log, init_database
            await init_database()

            limit = request.args.get('limit', 150, type=int) or 150
            search = (request.args.get('search') or '').strip()
            items = await get_hwid_blocklist_log(limit=limit, search=search)
            return jsonify({'success': True, 'items': items, 'total': len(items), 'search': search})
        except Exception as e:
            logger.error(f"HWID blocklist log error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/preview')
    async def api_hwid_control_preview():
        """Превью аккаунтов по HWID перед блокировкой."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import init_database, is_hwid_blocked
            await init_database()

            hwid = (request.args.get('hwid') or '').strip()
            if not hwid or hwid == '-':
                return jsonify({'success': False, 'error': 'Укажите HWID'}), 400

            accounts = await _hwid_control_resolve_accounts(hwid)
            return jsonify({
                'success': True,
                'hwid': hwid,
                'accounts': accounts,
                'accounts_count': len(accounts),
                'is_blocked': await is_hwid_blocked(hwid),
            })
        except Exception as e:
            logger.error(f"HWID preview error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/block', methods=['POST'])
    async def api_hwid_control_block():
        """Заблокировать HWID и сохранить снимок найденных аккаунтов в журнал."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import block_hwid, init_database
            await init_database()

            payload = await request.get_json(silent=True) or {}
            hwid = (payload.get('hwid') or '').strip()
            reason = (payload.get('reason') or '').strip()
            if not hwid or hwid == '-':
                return jsonify({'success': False, 'error': 'Укажите HWID'}), 400

            accounts = await _hwid_control_resolve_accounts(hwid)
            # Если фронт передал снимок из проверки — дополняем/используем его
            payload_accounts = payload.get('accounts')
            if isinstance(payload_accounts, list) and payload_accounts and not accounts:
                accounts = payload_accounts

            actor = _hwid_control_actor()
            ok = await block_hwid(
                hwid, reason=reason, actor=actor, accounts=accounts,
            )
            if not ok:
                return jsonify({'success': False, 'error': 'Не удалось заблокировать HWID'}), 400
            return jsonify({
                'success': True,
                'hwid': hwid,
                'accounts': accounts,
                'accounts_count': len(accounts),
                'is_blocked': True,
            })
        except Exception as e:
            logger.error(f"HWID block error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/unblock', methods=['POST'])
    async def api_hwid_control_unblock():
        """Разблокировать HWID."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import unblock_hwid, init_database
            await init_database()

            payload = await request.get_json(silent=True) or {}
            hwid = (payload.get('hwid') or '').strip()
            if not hwid or hwid == '-':
                return jsonify({'success': False, 'error': 'Укажите HWID'}), 400

            ok = await unblock_hwid(hwid, actor=_hwid_control_actor())
            if not ok:
                return jsonify({'success': False, 'error': 'HWID не найден в blocklist или уже разблокирован'}), 404
            return jsonify({'success': True, 'hwid': hwid})
        except Exception as e:
            logger.error(f"HWID unblock error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/clear-blocklist', methods=['POST'])
    async def api_hwid_control_clear_blocklist():
        """Полная очистка таблицы hwid_blocklist."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import clear_hwid_blocklist, init_database
            await init_database()
            deleted = await clear_hwid_blocklist()
            logger.warning(
                'HWID blocklist cleared by %s, deleted=%s',
                _hwid_control_actor(), deleted,
            )
            return jsonify({'success': True, 'deleted': deleted})
        except Exception as e:
            logger.error(f"HWID clear blocklist error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/clear-log', methods=['POST'])
    async def api_hwid_control_clear_log():
        """Полная очистка журнала hwid_blocklist_log."""
        try:
            err_resp = _devices_db_check()
            if err_resp is not None:
                return err_resp

            from devices.database import clear_hwid_blocklist_log, init_database
            await init_database()
            deleted = await clear_hwid_blocklist_log()
            logger.warning(
                'HWID blocklist log cleared by %s, deleted=%s',
                _hwid_control_actor(), deleted,
            )
            return jsonify({'success': True, 'deleted': deleted})
        except Exception as e:
            logger.error(f"HWID clear log error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/task-settings', methods=['POST'])
    async def api_hwid_control_task_settings():
        """Сохранить настройки фоновой задачи HWID Control."""
        try:
            from web_admin.core.hwid_control_scanner import save_hwid_control_task_settings

            data = await request.get_json(silent=True) or {}
            task_settings = await save_hwid_control_task_settings(
                enabled=bool(data.get('enabled')),
                interval_min=int(data.get('interval_min', 10)),
                min_accounts=int(data.get('min_accounts', 2)),
                tolerance=float(data.get('tolerance', 1.5)),
                trial_abuse_only=bool(data.get('trial_abuse_only', True)),
                include_blocked=bool(data.get('include_blocked', False)),
                ignore_hwids=str(data.get('ignore_hwids') or '').strip(),
                notify_tg_ids=str(data.get('notify_tg_ids') or '').strip(),
            )
            from web_admin.core.hwid_control_scanner import get_hwid_control_task_status
            return jsonify({
                'success': True,
                'settings': task_settings,
                'status': get_hwid_control_task_status(),
            })
        except Exception as e:
            logger.error(f"HWID task settings error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 400

    @admin_bp_instance.route('/api/reports/hwid-control/trial-abuse', methods=['POST'])
    async def api_hwid_control_trial_abuse_settings():
        """Сохранить runtime-проверку абуза триала по HWID (xuiweb, без blocklist)."""
        try:
            from web_admin.core.trial_hwid_abuse import save_trial_hwid_abuse_settings

            data = await request.get_json(silent=True) or {}
            settings = await save_trial_hwid_abuse_settings(
                enabled=bool(data.get('enabled')),
                threshold=int(data.get('threshold', 3)),
            )
            return jsonify({'success': True, 'settings': settings})
        except Exception as e:
            logger.error(f"HWID trial-abuse settings error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 400

    @admin_bp_instance.route('/api/reports/hwid-control/trial-abuse/journal')
    async def api_hwid_control_trial_abuse_journal():
        """Журнал срабатываний абуза триала: поиск по HWID / UUID / telegram_id."""
        try:
            from web_admin.core.trial_hwid_abuse import list_trial_hwid_abuse_journal

            q = (request.args.get('q') or request.args.get('search') or '').strip()
            limit = int(request.args.get('limit', 80))
            data = await list_trial_hwid_abuse_journal(search=q, limit=limit)
            return jsonify({'success': True, **data})
        except Exception as e:
            logger.error(f"HWID trial-abuse journal error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/trial-abuse/journal/purge', methods=['POST'])
    async def api_hwid_control_trial_abuse_journal_purge():
        """Очистить журнал срабатываний абуза триала."""
        try:
            from web_admin.core.trial_hwid_abuse import purge_trial_hwid_abuse_journal

            deleted = await purge_trial_hwid_abuse_journal()
            logger.info(
                'trial hwid abuse journal cleared by %s, deleted=%s',
                _hwid_control_actor(), deleted,
            )
            return jsonify({'success': True, 'deleted': deleted})
        except Exception as e:
            logger.error(f"HWID trial-abuse journal purge error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/task-status')
    async def api_hwid_control_task_status():
        try:
            from web_admin.core.hwid_control_scanner import (
                get_hwid_control_task_status,
                load_hwid_control_task_settings,
            )
            return jsonify({
                'success': True,
                'status': get_hwid_control_task_status(),
                'settings': await load_hwid_control_task_settings(),
            })
        except Exception as e:
            logger.error(f"HWID task status error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/task-journal')
    async def api_hwid_control_task_journal():
        try:
            from web_admin.core.hwid_control_journal import list_journal_runs

            page = int(request.args.get('page', 1))
            limit = int(request.args.get('limit', 30))
            hwid = (request.args.get('hwid') or '').strip() or None
            data = await list_journal_runs(page=page, limit=limit, hwid=hwid)
            return jsonify({'success': True, **data})
        except Exception as e:
            logger.error(f"HWID task journal error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/task-journal/<run_id>')
    async def api_hwid_control_task_journal_run(run_id: str):
        try:
            from web_admin.core.hwid_control_journal import get_journal_run

            hwid = (request.args.get('hwid') or '').strip() or None
            data = await get_journal_run(run_id, hwid=hwid)
            if not data:
                return jsonify({'success': False, 'error': 'not_found'}), 404
            return jsonify({'success': True, **data})
        except Exception as e:
            logger.error(f"HWID task journal run error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/reports/hwid-control/task-journal/purge', methods=['POST'])
    async def api_hwid_control_task_journal_purge():
        try:
            from web_admin.core.hwid_control_journal import purge_journal

            data = await request.get_json(silent=True) or {}
            mode = str(data.get('mode') or '').strip().lower()
            result = await purge_journal(mode=mode)
            return jsonify({'success': True, **result})
        except ValueError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        except Exception as e:
            logger.error(f"HWID task journal purge error: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500


def _format_time_ago(dt: datetime) -> str:
    """Форматирует время в формат 'X секунд/минут/часов назад'.

    Время в БД (REDACTED_CONFIG_VALUE_access.access_time) пишется как
    datetime.utcnow().isoformat() — naive UTC. Поэтому naive datetime
    трактуем как UTC, чтобы корректно сравнивать с текущим временем
    независимо от часового пояса сервера (MSK/UTC и т.д.).
    """
    from datetime import timezone
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    delta = now - dt
    total_seconds = delta.total_seconds()

    # Защита от отрицательной разницы (рассинхрон часов): считаем как «только что»
    if total_seconds < 0:
        return 'только что'

    if total_seconds < 60:
        seconds = int(total_seconds)
        if seconds == 0:
            return 'только что'
        return f'{seconds} сек. назад'
    elif total_seconds < 3600:
        minutes = int(total_seconds / 60)
        return f'{minutes} мин. назад'
    elif total_seconds < 86400:
        hours = int(total_seconds / 3600)
        return f'{hours} ч. назад'
    else:
        days = int(total_seconds / 86400)
        return f'{days} дн. назад'


def _format_bytes(bytes_value: int) -> str:
    """Форматирует байты в читаемый формат"""
    if bytes_value is None:
        return '—'
    
    for unit in ['Б', 'КБ', 'МБ', 'ГБ']:
        if bytes_value < 1024.0:
            return f'{bytes_value:.1f} {unit}'
        bytes_value /= 1024.0
    return f'{bytes_value:.1f} ТБ'

