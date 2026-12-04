from quart import render_template, request, redirect, url_for, flash, jsonify, session
import json
import re

from src.pay.paid_instrument import PAID_INSTRUMENT_LABELS

_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_STATUS_VALUES = ('all', 'succeeded', 'processing', 'pending', 'failed', 'canceled', 'refunded')

# Кассы — те же каналы, что пишутся в payment_id / metadata.
PAYMENT_KASSA = (
    ('yookassa', 'YooKassa'),
    ('platega', 'Platega'),
    ('paydex', 'Paydex'),
    ('wata', 'Wata'),
    ('wata2', 'Wata 2'),
    ('yoomoney', 'YooMoney'),
    ('tgstar', 'TG Star'),
    ('cryptobot', 'CryptoBot'),
)
_KASSA_KEYS = {key for key, _label in PAYMENT_KASSA}
_KASSA_SQL = {
    'yookassa': (
        "(payment_id LIKE 'YK_%' OR lower(payment_id) LIKE '%yookassa%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%yookassa%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) IN ('yk', 'yookassa')"
        " OR TRIM(COALESCE(json_extract(metadata_json, '$.yookassa_shop_id'), '')) != '')"
    ),
    'platega': (
        "(payment_id LIKE 'PLATEGA_%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%platega%')"
    ),
    'paydex': (
        "(payment_id LIKE 'PAYDEX_%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%paydex%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.cms_name'), '')) LIKE '%paydex%')"
    ),
    'wata2': (
        "(payment_id LIKE 'WATA2_%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%wata2%')"
    ),
    'wata': (
        "((payment_id LIKE 'WATA_%' AND payment_id NOT LIKE 'WATA2_%')"
        " OR (lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%wata%'"
        " AND lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) NOT LIKE '%wata2%'))"
    ),
    'yoomoney': (
        "(payment_id LIKE 'YOOMONEY_%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%yoomoney%')"
    ),
    'tgstar': (
        "(payment_id LIKE 'TGSTAR_%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%tgstar%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%tg star%')"
    ),
    'cryptobot': (
        "(payment_id LIKE 'CRYPTOBOT_%' OR payment_id LIKE 'CRYPTO_%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%cryptobot%'"
        " OR lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE '%crypto%')"
    ),
}

# Способ оплаты: СБП и карта первыми, дальше остальные известные.
_INSTRUMENT_ORDER = (
    'sbp', 'bank_card', 'sberbank', 'tinkoff_bank', 'yoomoney', 'mir_pay', 'alfa_pay', 'crypto',
)


def _paid_instrument_from_metadata(metadata: dict | None) -> str:
    from src.pay.paid_instrument import paid_instrument_from_metadata
    return paid_instrument_from_metadata(metadata)


def _payment_source_from_metadata(metadata: dict | None) -> str | None:
    """Источник вызова оплаты из metadata_json: site | telegram."""
    if not metadata:
        return None
    raw = str(metadata.get('registration_type') or '').strip().lower()
    if raw == 'site':
        return 'site'
    if raw in ('bot', 'telegram'):
        return 'telegram'
    return None


def _parse_filter_date(raw: str | None) -> str:
    text = (raw or '').strip()
    if not _DATE_RE.fullmatch(text):
        return ''
    year, month, day = (int(part) for part in text.split('-'))
    if month < 1 or month > 12 or day < 1 or day > 31:
        return ''
    return text


def read_payment_list_filters() -> dict:
    status = (request.args.get('status') or 'all').strip()
    if status not in _STATUS_VALUES:
        status = 'all'
    provider = (request.args.get('provider') or 'all').strip().lower()
    if provider not in _KASSA_KEYS:
        provider = 'all'
    instrument = (request.args.get('instrument') or 'all').strip().lower()
    if instrument not in PAID_INSTRUMENT_LABELS:
        instrument = 'all'
    date_from = _parse_filter_date(request.args.get('date_from'))
    date_to = _parse_filter_date(request.args.get('date_to'))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    return {
        'status': status,
        'q': (request.args.get('q') or '').strip(),
        'date_from': date_from,
        'date_to': date_to,
        'provider': provider,
        'instrument': instrument,
    }


def payment_list_query(filters: dict) -> dict:
    """Аргументы url_for без пустых значений."""
    out = {'status': filters['status']}
    if filters.get('q'):
        out['q'] = filters['q']
    if filters.get('date_from'):
        out['date_from'] = filters['date_from']
    if filters.get('date_to'):
        out['date_to'] = filters['date_to']
    if filters.get('provider') and filters['provider'] != 'all':
        out['provider'] = filters['provider']
    if filters.get('instrument') and filters['instrument'] != 'all':
        out['instrument'] = filters['instrument']
    return out


async def payments_where(filters: dict) -> tuple[str, list]:
    """WHERE для списка платежей. Касса и способ не подставляются строкой из запроса."""
    from web_admin.async_db import async_query_db

    where_parts: list[str] = []
    where_args: list = []
    status_filter = filters['status']
    search_query = filters.get('q') or ''

    if status_filter == 'succeeded':
        where_parts.append("status = 'succeeded'")
    elif status_filter == 'processing':
        where_parts.append("status = 'processing'")
    elif status_filter == 'pending':
        where_parts.append("status = 'pending'")
    elif status_filter == 'refunded':
        where_parts.append("status = 'refunded'")
    elif status_filter == 'failed':
        where_parts.append("status = 'failed'")
    elif status_filter == 'canceled':
        where_parts.append("status = 'canceled'")

    if filters.get('date_from'):
        where_parts.append('date(created_at) >= date(?)')
        where_args.append(filters['date_from'])
    if filters.get('date_to'):
        where_parts.append('date(created_at) <= date(?)')
        where_args.append(filters['date_to'])

    provider_sql = _KASSA_SQL.get(filters.get('provider') or '')
    if provider_sql:
        where_parts.append(provider_sql)

    if filters.get('instrument') and filters['instrument'] != 'all':
        where_parts.append(
            "lower(COALESCE(json_extract(metadata_json, '$.paid_instrument'), '')) = ?"
        )
        where_args.append(filters['instrument'])

    if search_query:
        user_like = f'%{search_query}%'
        matched_user_rows = await async_query_db(
            """SELECT telegram_id FROM users
               WHERE COALESCE(username,'')         LIKE ? COLLATE NOCASE
                  OR COALESCE(real_username,'')    LIKE ? COLLATE NOCASE
                  OR COALESCE(email,'')            LIKE ? COLLATE NOCASE
                  OR COALESCE(xui_client_email,'') LIKE ? COLLATE NOCASE
               LIMIT 500""",
            (user_like, user_like, user_like, user_like),
        )
        matched_tg_ids = [
            int(dict(row)['telegram_id'])
            for row in matched_user_rows
            if dict(row).get('telegram_id') is not None
        ]
        search_or = ['payment_id LIKE ? COLLATE NOCASE']
        search_args = [user_like]
        if search_query.lstrip('-').isdigit():
            search_or.append('telegram_id = ?')
            search_args.append(int(search_query))
        if matched_tg_ids:
            placeholders = ','.join(['?'] * len(matched_tg_ids))
            search_or.append(f'telegram_id IN ({placeholders})')
            search_args.extend(matched_tg_ids)
        where_parts.append('(' + ' OR '.join(search_or) + ')')
        where_args.extend(search_args)

    where_sql = ('WHERE ' + ' AND '.join(where_parts)) if where_parts else ''
    return where_sql, where_args


def _user_registration_source(telegram_id: int, registration_type: str | None) -> str:
    """Источник регистрации пользователя: site | telegram."""
    reg_type = (registration_type or '').strip().lower()
    try:
        tid = int(telegram_id or 0)
    except (TypeError, ValueError):
        tid = 0
    if reg_type == 'site' or tid >= 10000000000:
        return 'site'
    return 'telegram'


def attach_payment_routes(admin_bp):
    async def payments_view():
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        filters = read_payment_list_filters()
        status_filter = filters['status']
        search_query = filters['q']
        from web_admin.async_db import async_query_db, async_execute_db

        where_sql, where_args = await payments_where(filters)

        payments = await async_query_db(
            f"SELECT * FROM payments {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            tuple(where_args) + (per_page, offset)
        )
        total_row = await async_query_db(
            f"SELECT COUNT(*) AS cnt FROM payments {where_sql}",
            tuple(where_args), one=True
        )
        total = (total_row['cnt'] if total_row else 0)
        total_pages = (total + per_page - 1) // per_page

        # Получаем username и источник регистрации для каждого платежа
        user_ids = [dict(p)['telegram_id'] for p in payments]
        users = {}
        user_sources = {}
        if user_ids:
            q = f"SELECT telegram_id, username, real_username, registration_type FROM users WHERE telegram_id IN ({','.join(['?']*len(user_ids))})"
            for u in (await async_query_db(q, user_ids)):
                u_dict = dict(u)
                # Используем username (first_name) - может быть кириллицей, английским и со смайликами
                # Если username нет, используем real_username без @, иначе telegram_id
                display_name = u_dict.get('username')
                if not display_name:
                    real_username = u_dict.get('real_username')
                    if real_username:
                        # Убираем @ если он есть в начале
                        display_name = real_username.lstrip('@')
                    else:
                        display_name = str(u_dict['telegram_id'])
                users[u_dict['telegram_id']] = display_name
                user_sources[u_dict['telegram_id']] = _user_registration_source(
                    u_dict['telegram_id'],
                    u_dict.get('registration_type'),
                )

        # Извлекаем информацию о тарифах и методах платежа из metadata_json
        tariff_ids = set()
        traffic_topup_tariff_ids = set()
        payments_with_metadata = []
        for p in payments:
            p_dict = dict(p)
            metadata_json = p_dict.get('metadata_json')
            tariff_info = None
            payment_method = None
            payment_type = None
            paid_instrument = ""
            payment_source = None
            
            # Определяем метод платежа из payment_id или metadata
            payment_id = p_dict.get('payment_id', '')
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
                    payment_source = _payment_source_from_metadata(metadata)
                    payment_type = metadata.get('payment_type')
                    paid_instrument = _paid_instrument_from_metadata(metadata)
                    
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
                    if payment_type == 'traffic_renewal':
                        # Для продления трафика используем тарифы докупки трафика
                        tariff_id = metadata.get('tariff_id')
                        traffic_to_add_gb = metadata.get('traffic_to_add_gb')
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
                    elif payment_type == 'device_limit_upgrade':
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
                    else:
                        # Для обычных платежей используем тарифы подписки
                        tariff_id = metadata.get('tariff_id')
                        subscription_days = metadata.get('REDACTED_CONFIG_VALUE_days') or metadata.get('days')  # Поддержка разных форматов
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
                                # Если tariff_id не число, используем только дни
                                if subscription_days:
                                    tariff_info = {'type': 'REDACTED_CONFIG_VALUE', 'days': subscription_days, 'limit_ip': md_limit_ip}
                                else:
                                    tariff_info = None
                        elif subscription_days:
                            # Если нет tariff_id, но есть дни, показываем только дни
                            tariff_info = {'type': 'REDACTED_CONFIG_VALUE', 'days': subscription_days, 'limit_ip': md_limit_ip}
                        else:
                            tariff_info = None
                except:
                    pass
            
            # Если метод все еще не определен, используем "Неизвестно"
            if not payment_method:
                payment_method = 'Неизвестно'
            
            # Нормализуем название метода для CSS класса (убираем пробелы, приводим к нижнему регистру)
            payment_method_normalized = payment_method.lower().replace(' ', '-').replace('_', '-')
            # Специальная обработка для "TG Star" -> "tg-star"
            if payment_method_normalized == 'tg-star':
                payment_method_normalized = 'tg-star'
            elif payment_method_normalized == 'tgstar':
                payment_method_normalized = 'tg-star'
            
            p_dict['tariff_info'] = tariff_info
            p_dict['payment_method'] = payment_method
            p_dict['payment_method_normalized'] = payment_method_normalized
            p_dict['paid_instrument'] = paid_instrument
            p_dict['payment_type'] = payment_type
            p_dict['payment_source'] = payment_source
            p_dict['registration_source'] = user_sources.get(p_dict.get('telegram_id'))
            # Извлекаем ID без префикса для копирования
            if payment_id:
                # Убираем префиксы типа "PLATEGA_", "YOOMONEY_", "YK_", "CRYPTO_", "CRYPTOBOT_" и т.д.
                clean_id = payment_id
                prefixes = ['WATA_', 'PAYDEX_', 'PLATEGA_', 'YOOMONEY_', 'YK_', 'CRYPTOBOT_', 'CRYPTO_', 'TGSTAR_', 'USDT_']
                for prefix in prefixes:
                    if clean_id.startswith(prefix):
                        clean_id = clean_id[len(prefix):]
                        break
                p_dict['payment_id_clean'] = clean_id
            else:
                p_dict['payment_id_clean'] = payment_id
            
            payments_with_metadata.append(p_dict)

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

        # Статистика — только успешные RUB-платежи
        stats = {}
        # Всего
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB'", (), one=True)
        stats['all_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['all_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['by_currency'] = []
        # За месяц (UTC-сутки, как в аналитике)
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB' AND datetime(created_at) >= datetime('now', 'start of month')", (), one=True)
        stats['month_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['month_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['month_by_currency'] = []
        # За неделю
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB' AND created_at >= datetime('now', '-7 days')", (), one=True)
        stats['week_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['week_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['week_by_currency'] = []
        # За сегодня (UTC-сутки, как в аналитике)
        row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB' AND datetime(created_at) >= datetime('now', 'start of day')", (), one=True)
        stats['today_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
        stats['today_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
        stats['today_by_currency'] = []
        pay_query = payment_list_query(filters)
        search_reset = {key: value for key, value in pay_query.items() if key != 'q'}
        instruments = [
            (key, PAID_INSTRUMENT_LABELS[key])
            for key in _INSTRUMENT_ORDER
            if key in PAID_INSTRUMENT_LABELS
        ]
        return await render_template(
            'payments.html',
            payments=payments_with_metadata,
            users=users,
            tariffs=tariffs,
            traffic_topup_tariffs=traffic_topup_tariffs,
            page=page,
            total_pages=total_pages,
            status_filter=status_filter,
            search_query=search_query,
            stats=stats,
            filters=filters,
            pay_query=pay_query,
            search_reset=search_reset,
            kassa_options=PAYMENT_KASSA,
            instrument_options=instruments,
        )

    async def clear_pending_payments_view():
        if session.get('admin_role') != 'admin':
            return '', 403
        from web_admin.async_db import async_query_db, async_execute_db
        from web_admin.core.admin_action_log import log_admin_action
        # Сутки — календарные UTC, как карточка «За сутки» на этой странице.
        older_than_today = (
            "status = 'canceled' AND datetime(created_at) < datetime('now', 'start of day')"
        )
        try:
            rows = await async_query_db(
                f"SELECT payment_id FROM payments WHERE {older_than_today} ORDER BY created_at",
                (),
            )
            ids = [str(r['payment_id']) for r in (rows or []) if r.get('payment_id')]
            if ids:
                await async_execute_db(f"DELETE FROM payments WHERE {older_than_today}", ())
                await log_admin_action(
                    action_type='delete_canceled_payments',
                    target_type='payment',
                    target_id=str(len(ids)),
                    summary=f'Удалены отменённые платежи старше текущих суток (UTC): {len(ids)}',
                    details={'count': len(ids), 'payment_ids': '\n'.join(ids)},
                )
            await flash(
                f'Удалено отменённых платежей старше текущих суток: {len(ids)}. За сегодня оставлены.',
                'success',
            )
        except Exception as e:
            await flash(f'Ошибка удаления отменённых: {e}', 'danger')
        filters = read_payment_list_filters()
        page = int(request.args.get('page', 1))
        return redirect(url_for('admin.payments', page=page, **payment_list_query(filters)))

    async def payments_data_api():
        """API endpoint для получения данных платежей в JSON формате (для автообновления)"""
        from web_admin.async_db import async_query_db
        try:
            page = request.args.get('page', 1, type=int)
            per_page = 20
            offset = (page - 1) * per_page
            filters = read_payment_list_filters()
            status_filter = filters['status']
            where_sql, where_args = await payments_where(filters)
            payments = await async_query_db(
                f"SELECT * FROM payments {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(where_args) + (per_page, offset),
            )
            total_row = await async_query_db(
                f"SELECT COUNT(*) AS cnt FROM payments {where_sql}",
                tuple(where_args),
                one=True,
            )
            total = (total_row['cnt'] if total_row else 0)
            total_pages = (total + per_page - 1) // per_page

            # Получаем username и источник регистрации для каждого платежа
            user_ids = [dict(p)['telegram_id'] for p in payments]
            users = {}
            user_sources = {}
            if user_ids:
                q = f"SELECT telegram_id, username, real_username, registration_type FROM users WHERE telegram_id IN ({','.join(['?']*len(user_ids))})"
                for u in (await async_query_db(q, user_ids)):
                    u_dict = dict(u)
                    display_name = u_dict.get('username')
                    if not display_name:
                        real_username = u_dict.get('real_username')
                        if real_username:
                            display_name = real_username.lstrip('@')
                        else:
                            display_name = str(u_dict['telegram_id'])
                    users[u_dict['telegram_id']] = display_name
                    user_sources[u_dict['telegram_id']] = _user_registration_source(
                        u_dict['telegram_id'],
                        u_dict.get('registration_type'),
                    )

            # Извлекаем информацию о тарифах и методах платежа из metadata_json
            tariff_ids = set()
            traffic_topup_tariff_ids = set()
            payments_with_metadata = []
            for p in payments:
                p_dict = dict(p)
                metadata_json = p_dict.get('metadata_json')
                tariff_info = None
                payment_method = None
                paid_instrument = ""
                payment_type = None
                payment_source = None
                
                payment_id = p_dict.get('payment_id', '')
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
                        paid_instrument = _paid_instrument_from_metadata(metadata)
                        payment_source = _payment_source_from_metadata(metadata)
                        payment_type = metadata.get('payment_type')
                        
                        if not payment_method:
                            payment_method = metadata.get('payment_method') or metadata.get('cms_name')
                            if payment_method:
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
                        
                        if payment_type == 'traffic_renewal':
                            tariff_id = metadata.get('tariff_id')
                            traffic_to_add_gb = metadata.get('traffic_to_add_gb')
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
                        elif payment_type == 'device_limit_upgrade':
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
                        else:
                            tariff_id = metadata.get('tariff_id')
                            subscription_days = metadata.get('REDACTED_CONFIG_VALUE_days') or metadata.get('days')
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
                
                if not payment_method:
                    payment_method = 'Неизвестно'
                
                payment_method_normalized = payment_method.lower().replace(' ', '-').replace('_', '-')
                if payment_method_normalized == 'tg-star':
                    payment_method_normalized = 'tg-star'
                elif payment_method_normalized == 'tgstar':
                    payment_method_normalized = 'tg-star'
                
                p_dict['tariff_info'] = tariff_info
                p_dict['payment_method'] = payment_method
                p_dict['payment_method_normalized'] = payment_method_normalized
                p_dict['paid_instrument'] = paid_instrument
                p_dict['payment_type'] = payment_type
                p_dict['payment_source'] = payment_source
                p_dict['registration_source'] = user_sources.get(p_dict.get('telegram_id'))
                
                if payment_id:
                    clean_id = payment_id
                    prefixes = ['WATA_', 'PAYDEX_', 'PLATEGA_', 'YOOMONEY_', 'YK_', 'CRYPTOBOT_', 'CRYPTO_', 'TGSTAR_', 'USDT_']
                    for prefix in prefixes:
                        if clean_id.startswith(prefix):
                            clean_id = clean_id[len(prefix):]
                            break
                    p_dict['payment_id_clean'] = clean_id
                else:
                    p_dict['payment_id_clean'] = payment_id
                
                payments_with_metadata.append(p_dict)

            # Получаем названия тарифов подписки (+ limit_ip / traffic_gb)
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

            # Статистика — только успешные RUB-платежи (для админа)
            stats = {}
            if session.get('admin_role') == 'admin':
                row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB'", (), one=True)
                stats['all_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
                stats['all_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
                stats['by_currency'] = []
                row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB' AND datetime(created_at) >= datetime('now', 'start of month')", (), one=True)
                stats['month_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
                stats['month_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
                stats['month_by_currency'] = []
                row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB' AND created_at >= datetime('now', '-7 days')", (), one=True)
                stats['week_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
                stats['week_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
                stats['week_by_currency'] = []
                row = await async_query_db("SELECT COUNT(*) AS cnt, SUM(amount) AS total FROM payments WHERE status = 'succeeded' AND currency = 'RUB' AND datetime(created_at) >= datetime('now', 'start of day')", (), one=True)
                stats['today_count'] = (row[0] if isinstance(row, tuple) else row['cnt']) or 0
                stats['today_sum']   = (row[1] if isinstance(row, tuple) else row['total']) or 0
                stats['today_by_currency'] = []
            
            return jsonify({
                'success': True,
                'payments': payments_with_metadata,
                'users': users,
                'tariffs': tariffs,
                'traffic_topup_tariffs': traffic_topup_tariffs,
                'stats': stats,
                'page': page,
                'total_pages': total_pages,
                'status_filter': status_filter
            })
        except Exception as e:
            import traceback
            return jsonify({
                'success': False,
                'error': str(e),
                'traceback': traceback.format_exc()
            }), 500

    # Регистрация маршрутов
    admin_bp.add_url_rule('/payments', view_func=payments_view, endpoint='payments')
    admin_bp.add_url_rule('/payments/clear_pending', view_func=clear_pending_payments_view, methods=['POST'], endpoint='clear_pending_payments')
    admin_bp.add_url_rule('/payments/data', view_func=payments_data_api, endpoint='payments_data')


