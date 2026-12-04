"""
/analytics — комплексный раздел аналитики для админки.

Содержит:
  • KPI-плашки (юзеры, активные подписки, выручка, средний чек, конверсия, churn)
  • Графики регистраций и выручки по дням (Chart.js)
  • Распределения: методы оплаты, статусы подписок, источники регистрации
  • Топ тарифов / топ клиентов
  • Воронка: registered → first paid → repeat
  • Скидка возвращения: уведомления → вызов платежа → оплата
  • Реферальные метрики

Один SSR-роут /analytics + один JSON-эндпоинт
/analytics/data?period=7d|30d|90d|365d|all|custom&from=YYYY-MM-DD&to=YYYY-MM-DD.
Ручной период — календарные сутки UTC (from включительно, to+1 исключительно).
Все цифры — только успешные платежи в RUB (как в /payments).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from quart import render_template, request, jsonify, session, g

import db_helpers


def _can_view_analytics() -> bool:
    """Аналитику видит админ всегда; модератор — если ему выдан раздел 'analytics'."""
    if session.get('admin_role') == 'admin':
        return True
    secs = getattr(g, 'moderator_visible_sections', None)
    return bool(secs) and 'analytics' in secs


# ── Период — единая утилита (UTC) ─────────────────────────────────────────────
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_CUSTOM_MAX_DAYS = 1826  # 5 лет

_PERIODS = {
    '7d':   ("datetime('now', '-7 days')",   7,   'day',  '7 дней'),
    '30d':  ("datetime('now', '-30 days')",  30,  'day',  '30 дней'),
    '90d':  ("datetime('now', '-90 days')",  90,  'day',  '90 дней'),
    '365d': ("datetime('now', '-365 days')", 365, 'month', 'год'),
    'all':  (None,                            None, 'month', 'всё время'),
}


@dataclass(frozen=True)
class PeriodWindow:
    key: str
    since_sql: str | None
    until_sql: str | None
    days: int | None
    group_kind: str
    label: str
    from_day: str | None = None
    to_day: str | None = None
    error: str | None = None


def _parse_utc_date(raw: str | None) -> date | None:
    s = (raw or '').strip()
    if not _DATE_RE.match(s):
        return None
    try:
        return datetime.strptime(s, '%Y-%m-%d').date()
    except ValueError:
        return None


def _sql_date_literal(d: date) -> str:
    """Календарный день UTC как безопасный SQL-литерал (только после parse)."""
    return f"'{d.isoformat()}'"


def _resolve_period(
    period: str,
    from_raw: str | None = None,
    to_raw: str | None = None,
) -> PeriodWindow:
    """Пресет или custom from/to (календарные сутки UTC)."""
    key = (period or '30d').strip().lower()
    if key == 'custom':
        start = _parse_utc_date(from_raw)
        end = _parse_utc_date(to_raw)
        if start is None or end is None:
            return PeriodWindow(
                key='custom', since_sql=None, until_sql=None, days=None,
                group_kind='day', label='период',
                error='Укажите даты «с» и «по» (UTC, ГГГГ-ММ-ДД)',
            )
        if start > end:
            start, end = end, start
        days = (end - start).days + 1
        if days > _CUSTOM_MAX_DAYS:
            return PeriodWindow(
                key='custom', since_sql=None, until_sql=None, days=None,
                group_kind='day', label='период',
                error='Период не больше 5 лет',
            )
        until = end + timedelta(days=1)
        return PeriodWindow(
            key='custom',
            since_sql=_sql_date_literal(start),
            until_sql=_sql_date_literal(until),
            days=days,
            group_kind='day' if days <= 90 else 'month',
            label=f'{start.strftime("%d.%m.%Y")} – {end.strftime("%d.%m.%Y")} UTC',
            from_day=start.isoformat(),
            to_day=end.isoformat(),
        )

    resolved = key if key in _PERIODS else '30d'
    since_sql, days, group_kind, label = _PERIODS[resolved]
    return PeriodWindow(
        key=resolved,
        since_sql=since_sql,
        until_sql=None,
        days=days,
        group_kind=group_kind,
        label=label,
    )


def _date_filter_clause(col: str, since_sql: str | None, until_sql: str | None = None) -> str:
    """Безопасный сборщик WHERE-фрагмента по диапазону `col`."""
    parts: list[str] = []
    if since_sql:
        parts.append(f"{col} >= {since_sql}")
    if until_sql:
        parts.append(f"{col} < {until_sql}")
    return " AND ".join(parts) if parts else "1=1"


def _payment_method_from_id(pid: str) -> str | None:
    if not pid:
        return None
    pid_l = pid.lower()
    if pid.startswith('WATA2_'):                    return 'Wata 2'
    if pid.startswith('WATA_'):                      return 'Wata'
    if pid.startswith('PAYDEX_'):                  return 'Paydex'
    if pid.startswith('PLATEGA_'):                 return 'Platega'
    if pid.startswith('YOOMONEY_'):                return 'YooMoney'
    if pid.startswith('YK_') or 'yookassa' in pid_l: return 'YooKassa'
    if pid.startswith('CRYPTOBOT_') or pid.startswith('CRYPTO_'): return 'CryptoBot'
    if pid.startswith('TGSTAR_'):                  return 'TG Stars'
    if pid.startswith('USDT_'):                    return 'USDT'
    return None


def _normalize_method_name(name: str) -> str:
    name_l = (name or '').lower().strip()
    if not name_l: return 'Неизвестно'
    if 'wata2' in name_l: return 'Wata 2'
    if 'wata' in name_l: return 'Wata'
    if 'paydex' in name_l: return 'Paydex'
    if 'platega' in name_l or 'sbp' in name_l: return 'Platega'
    if 'yookassa' in name_l or name_l == 'yk':  return 'YooKassa'
    if 'yoomoney' in name_l:                    return 'YooMoney'
    if 'cryptobot' in name_l or 'crypto' in name_l: return 'CryptoBot'
    if 'tgstar' in name_l or 'tg star' in name_l or 'stars' in name_l: return 'TG Stars'
    if 'usdt' in name_l: return 'USDT'
    return name


def _parse_return_discount_meta(md: object) -> tuple[int, float | None] | None:
    """Скидка возвращения в metadata платежа: (percent, original_price|None)."""
    if not isinstance(md, dict):
        return None
    raw = md.get('return_discount_percent')
    try:
        pct = int(raw)
    except (TypeError, ValueError):
        return None
    if pct <= 0:
        return None
    orig_raw = md.get('return_discount_original_price')
    orig: float | None
    try:
        orig = float(orig_raw) if orig_raw is not None and orig_raw != '' else None
    except (TypeError, ValueError):
        orig = None
    return pct, orig


def _rd_saved_amount(amount: float, pct: int, orig: float | None) -> float:
    if orig is not None and orig > amount:
        return round(orig - amount, 2)
    if 0 < pct < 100:
        return round(amount * pct / (100.0 - pct), 2)
    return 0.0


async def _return_discount_stats(
    async_query_db, since_sql: str | None, succ_rows, until_sql: str | None = None,
) -> dict:
    """Воронка скидки возвращения + оплаты со скидкой за период."""
    empty = {
        'available': False,
        'funnel': {
            'offered': 0, 'notified': 0, 'consumed': 0, 'paid': 0,
            'closed': 0, 'waiting': 0,
        },
        'money': {'revenue': 0.0, 'discount': 0.0, 'payments': 0, 'payers': 0},
    }
    try:
        tbl = await async_query_db(
            "SELECT 1 AS ok FROM sqlite_master WHERE type='table' AND name='return_discounts'",
            (), one=True,
        )
    except Exception:
        return empty
    if not tbl:
        return empty

    offered_w = _date_filter_clause('offered_at', since_sql, until_sql)

    row = await async_query_db(
        f"""SELECT
                COUNT(*) AS offered,
                SUM(CASE WHEN COALESCE(notify_count, 0) > 0 THEN 1 ELSE 0 END) AS notified,
                SUM(CASE WHEN status = 'consumed' THEN 1 ELSE 0 END) AS consumed,
                SUM(CASE WHEN status = 'closed' THEN 1 ELSE 0 END) AS closed,
                SUM(CASE WHEN status = 'offered' THEN 1 ELSE 0 END) AS waiting
            FROM return_discounts
            WHERE {offered_w}""",
        (), one=True,
    )
    offered = int((row['offered'] if row else 0) or 0)
    notified = int((row['notified'] if row else 0) or 0)
    consumed = int((row['consumed'] if row else 0) or 0)
    closed = int((row['closed'] if row else 0) or 0)
    waiting = int((row['waiting'] if row else 0) or 0)

    paid = 0
    try:
        row = await async_query_db(
            f"""SELECT COUNT(*) AS cnt FROM return_discounts rd
                WHERE {offered_w}
                  AND EXISTS (
                    SELECT 1 FROM payments p
                    WHERE p.telegram_id = rd.telegram_id
                      AND p.status = 'succeeded' AND p.currency = 'RUB'
                      AND CAST(json_extract(p.metadata_json, '$.return_discount_percent') AS INTEGER) > 0
                  )""",
            (), one=True,
        )
        paid = int((row['cnt'] if row else 0) or 0)
    except Exception:
        paid_ids: set[int] = set()
        like_sql = (
            "SELECT telegram_id, metadata_json FROM payments "
            "WHERE status = 'succeeded' AND currency = 'RUB' "
            "AND telegram_id IS NOT NULL "
            "AND metadata_json LIKE '%return_discount_percent%'"
        )
        for r in (await async_query_db(like_sql, ()) or []):
            r = dict(r)
            try:
                md = json.loads(r.get('metadata_json') or '')
            except Exception:
                md = None
            if _parse_return_discount_meta(md):
                try:
                    paid_ids.add(int(r['telegram_id']))
                except (TypeError, ValueError):
                    continue
        if paid_ids:
            ph = ','.join(['?'] * len(paid_ids))
            row = await async_query_db(
                f"""SELECT COUNT(*) AS cnt FROM return_discounts
                    WHERE {offered_w} AND telegram_id IN ({ph})""",
                tuple(paid_ids), one=True,
            )
            paid = int((row['cnt'] if row else 0) or 0)

    money_revenue = 0.0
    money_discount = 0.0
    money_payments = 0
    period_payer_ids: set[int] = set()
    for p in succ_rows or []:
        p = dict(p)
        md_j = p.get('metadata_json')
        try:
            md = json.loads(md_j) if md_j else None
        except Exception:
            md = None
        parsed = _parse_return_discount_meta(md)
        if not parsed:
            continue
        pct, orig = parsed
        amount = float(p.get('amount') or 0)
        saved = _rd_saved_amount(amount, pct, orig)
        try:
            tid = int(p.get('telegram_id'))
        except (TypeError, ValueError):
            continue
        period_payer_ids.add(tid)
        money_revenue += amount
        money_discount += saved
        money_payments += 1

    return {
        'available': True,
        'funnel': {
            'offered': offered,
            'notified': notified,
            'consumed': consumed,
            'paid': paid,
            'closed': closed,
            'waiting': waiting,
        },
        'money': {
            'revenue': round(money_revenue, 2),
            'discount': round(money_discount, 2),
            'payments': money_payments,
            'payers': len(period_payer_ids),
        },
    }


def attach_analytics_routes(admin_bp):
    from web_admin.async_db import async_query_db

    # ── Главная страница ──────────────────────────────────────────────────────
    async def analytics_view():
        if not _can_view_analytics():
            return await render_template('analytics.html', forbidden=True)
        return await render_template('analytics.html', forbidden=False)

    # ── Данные для страницы (JSON) ───────────────────────────────────────────
    async def analytics_data():
        if not _can_view_analytics():
            return jsonify({'ok': False, 'error': 'forbidden'}), 403

        period = request.args.get('period', '30d')
        win = _resolve_period(
            period,
            request.args.get('from'),
            request.args.get('to'),
        )
        if win.error:
            return jsonify({'ok': False, 'error': win.error}), 400
        period = win.key
        since_sql, until_sql, days, group_kind = (
            win.since_sql, win.until_sql, win.days, win.group_kind,
        )

        # Где мы сейчас по таблицам
        try:
            user_columns = [c['name'] for c in (await async_query_db("PRAGMA table_info(users)", ()))]
        except Exception:
            user_columns = []
        has_blocked  = 'is_blocked'    in user_columns
        has_reg_type = 'registration_type' in user_columns
        has_free_ren = 'free_renewal_used' in user_columns
        has_trial    = 'is_trial_used' in user_columns

        blocked_filter = "AND COALESCE(is_blocked, 0) = 0" if has_blocked else ""

        # Where для периода (по конкретной колонке)
        users_period_w    = _date_filter_clause("created_at",  since_sql, until_sql)
        payments_period_w = _date_filter_clause("created_at",  since_sql, until_sql)

        # ── 1. Сводные KPI ───────────────────────────────────────────────────
        # Всего пользователей (без заблокированных)
        row = await async_query_db(
            f"SELECT COUNT(*) AS cnt FROM users WHERE 1=1 {blocked_filter}", (), one=True
        )
        users_total = (row['cnt'] if row else 0) or 0

        # Новые за период
        row = await async_query_db(
            f"SELECT COUNT(*) AS cnt FROM users WHERE {users_period_w} {blocked_filter}", (), one=True
        )
        users_new_period = (row['cnt'] if row else 0) or 0

        # Статусы подписок — единая Python-логика UTC (как на главной и в «Клиентах»)
        sub_stats = await db_helpers.aggregate_subscription_stats(exclude_blocked=bool(blocked_filter))
        subs_active = sub_stats['subs_active']
        subs_expired = sub_stats['subs_expired']
        subs_none = sub_stats['subs_none']
        subs_expiring_7d = sub_stats['subs_expiring_7d']

        # Заблокированные (если поле есть)
        blocked_count = 0
        if has_blocked:
            row = await async_query_db("SELECT COUNT(*) AS cnt FROM users WHERE is_blocked = 1", (), one=True)
            blocked_count = (row['cnt'] if row else 0) or 0

        # Триал использовали
        trial_used = 0
        trial_paid = 0
        if has_trial:
            row = await async_query_db(
                f"SELECT COUNT(*) AS cnt FROM users WHERE is_trial_used = 1 {blocked_filter}",
                (), one=True
            )
            trial_used = (row['cnt'] if row else 0) or 0

            # Конверсия триала: использовали триал И сделали хотя бы один успешный RUB-платёж
            row = await async_query_db(
                f"""SELECT COUNT(DISTINCT u.telegram_id) AS cnt
                    FROM users u
                    JOIN payments p ON p.telegram_id = u.telegram_id
                    WHERE u.is_trial_used = 1
                      AND p.status='succeeded' AND p.currency='RUB'
                      {('AND COALESCE(u.is_blocked, 0) = 0' if has_blocked else '')}""",
                (), one=True
            )
            trial_paid = (row['cnt'] if row else 0) or 0

        # Бесплатное продление использовали
        free_ren_used = 0
        if has_free_ren:
            row = await async_query_db(
                f"SELECT COUNT(*) AS cnt FROM users WHERE free_renewal_used = 1 {blocked_filter}",
                (), one=True
            )
            free_ren_used = (row['cnt'] if row else 0) or 0

        # Доход за период (только RUB succeeded)
        row = await async_query_db(
            f"""SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS cnt
                FROM payments
                WHERE status='succeeded' AND currency='RUB' AND {payments_period_w}""",
            (), one=True
        )
        revenue_period = float((row['total'] if row else 0) or 0)
        payments_succ_period = (row['cnt'] if row else 0) or 0

        # Доход всего время (RUB)
        row = await async_query_db(
            "SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS cnt FROM payments "
            "WHERE status='succeeded' AND currency='RUB'", (), one=True
        )
        revenue_total = float((row['total'] if row else 0) or 0)
        payments_succ_total = (row['cnt'] if row else 0) or 0

        # Уникальные плательщики за период
        row = await async_query_db(
            f"""SELECT COUNT(DISTINCT telegram_id) AS cnt FROM payments
                WHERE status='succeeded' AND currency='RUB' AND {payments_period_w}""",
            (), one=True
        )
        unique_payers_period = (row['cnt'] if row else 0) or 0

        # Уникальные плательщики всего
        row = await async_query_db(
            "SELECT COUNT(DISTINCT telegram_id) AS cnt FROM payments WHERE status='succeeded' AND currency='RUB'",
            (), one=True
        )
        unique_payers_total = (row['cnt'] if row else 0) or 0

        # Средний чек = revenue_period / payments_succ_period
        avg_check_period = (revenue_period / payments_succ_period) if payments_succ_period else 0
        # ARPU за период = revenue_period / unique_payers_period
        arpu_period = (revenue_period / unique_payers_period) if unique_payers_period else 0

        # ── Когортная конверсия ─────────────────────────────────────────────
        # Раньше формула была unique_payers_period / users_new_period — это
        # давало >100% (числитель — все плательщики периода вне зависимости от
        # даты регистрации; знаменатель — только новые юзеры). Теперь считаем
        # «сколько из НОВЫХ юзеров периода уже сделали платёж» — стабильно 0..100%.
        # На периоде 'all' since_sql=None → users_period_w = '1=1', т.е. это
        # глобальная конверсия (все юзеры → все, кто платил хотя бы раз).
        users_period_w_u = users_period_w.replace('created_at', 'u.created_at')
        u_blocked_join  = "AND COALESCE(u.is_blocked, 0) = 0" if has_blocked else ""
        row = await async_query_db(
            f"""SELECT COUNT(DISTINCT u.telegram_id) AS cnt
                FROM users u
                JOIN payments p ON p.telegram_id = u.telegram_id
                WHERE {users_period_w_u} {u_blocked_join}
                  AND p.status = 'succeeded' AND p.currency = 'RUB'""",
            (), one=True
        )
        cohort_paid_count = (row['cnt'] if row else 0) or 0
        conversion_period = (cohort_paid_count / users_new_period * 100) if users_new_period else 0

        # ── 2. Регистрации по дням (TG vs Сайт) ─────────────────────────────
        if group_kind == 'month':
            group_expr = "strftime('%Y-%m', created_at)"
        else:
            group_expr = "date(created_at)"

        if has_reg_type:
            rows_tg = await async_query_db(
                f"""SELECT {group_expr} AS p, COUNT(*) AS cnt FROM users
                    WHERE {users_period_w} {blocked_filter}
                      AND (registration_type = 'telegram' OR registration_type IS NULL OR registration_type = '')
                    GROUP BY {group_expr} ORDER BY p ASC""", ()
            )
            rows_site = await async_query_db(
                f"""SELECT {group_expr} AS p, COUNT(*) AS cnt FROM users
                    WHERE {users_period_w} {blocked_filter}
                      AND registration_type = 'site'
                    GROUP BY {group_expr} ORDER BY p ASC""", ()
            )
        else:
            rows_tg = await async_query_db(
                f"""SELECT {group_expr} AS p, COUNT(*) AS cnt FROM users
                    WHERE {users_period_w} {blocked_filter}
                    GROUP BY {group_expr} ORDER BY p ASC""", ()
            )
            rows_site = []

        tg_map   = {dict(r)['p']: dict(r)['cnt'] for r in rows_tg}
        site_map = {dict(r)['p']: dict(r)['cnt'] for r in rows_site}
        all_periods = sorted(set(list(tg_map.keys()) + list(site_map.keys())))

        registrations_chart = {
            'labels': all_periods,
            'tg':     [tg_map.get(p, 0)   for p in all_periods],
            'site':   [site_map.get(p, 0) for p in all_periods],
        }

        # ── 3. Платежи по дням (revenue + count) ────────────────────────────
        rows = await async_query_db(
            f"""SELECT {group_expr} AS p,
                       COALESCE(SUM(amount), 0) AS total,
                       COUNT(*) AS cnt
                FROM payments
                WHERE status='succeeded' AND currency='RUB' AND {payments_period_w}
                GROUP BY {group_expr} ORDER BY p ASC""",
            ()
        )
        pay_map_total = {dict(r)['p']: float(dict(r)['total'] or 0) for r in rows}
        pay_map_cnt   = {dict(r)['p']: int(dict(r)['cnt'] or 0)     for r in rows}
        pay_periods = sorted(pay_map_total.keys())

        revenue_chart = {
            'labels':  pay_periods,
            'revenue': [pay_map_total.get(p, 0) for p in pay_periods],
            'count':   [pay_map_cnt.get(p, 0)   for p in pay_periods],
        }

        # ── 4. Распределения ─────────────────────────────────────────────────
        # 4a. Источники регистрации
        sources = []
        if has_reg_type:
            rows = await async_query_db(
                f"""SELECT
                        CASE
                            WHEN registration_type = 'site' THEN 'Сайт'
                            ELSE 'Telegram'
                        END AS src,
                        COUNT(*) AS cnt
                    FROM users
                    WHERE {users_period_w} {blocked_filter}
                    GROUP BY src ORDER BY cnt DESC""", ()
            )
            sources = [{'label': dict(r)['src'], 'count': dict(r)['cnt']} for r in rows]

        # 4b. Статусы подписок (среди всех незаблокированных)
        sub_status = [
            {'label': 'Без подписки', 'count': subs_none},
            {'label': 'Активные', 'count': subs_active},
            {'label': 'Истёкшие', 'count': subs_expired},
        ]

        # 4d. Распределение пользователей по лимиту устройств (limit_ip)
        # Только клиенты с активной подпиской.
        limits_dist = []
        for lim in sorted(sub_stats['limits_by_active']):
            label = '∞ безлимит' if lim == 0 else f'Лимит {lim}'
            limits_dist.append({
                'label': label,
                'limit': lim,
                'count': sub_stats['limits_by_active'][lim],
            })

        # ── 5. Топ тарифов и методов оплаты — парсим metadata_json ─────────────
        # Тащим все succeeded RUB-платежи за период за один проход
        succ_rows = await async_query_db(
            f"""SELECT payment_id, telegram_id, amount, metadata_json, created_at
                FROM payments
                WHERE status='succeeded' AND currency='RUB' AND {payments_period_w}""",
            ()
        )

        method_agg: dict[str, dict] = {}    # name -> {count, total}
        type_agg = {                         # тип покупки
            'REDACTED_CONFIG_VALUE':   {'count': 0, 'total': 0.0},
            'traffic_topup':  {'count': 0, 'total': 0.0},
            'device_upgrade': {'count': 0, 'total': 0.0},
        }

        for p in succ_rows:
            p = dict(p)
            pid    = p.get('payment_id') or ''
            amount = float(p.get('amount') or 0)
            md_j   = p.get('metadata_json')

            # Метод оплаты — приоритет prefix → metadata.payment_method
            method = _payment_method_from_id(pid)
            ptype  = None

            if md_j:
                try:
                    md = json.loads(md_j)
                except Exception:
                    md = None
                if isinstance(md, dict):
                    if not method:
                        method = _normalize_method_name(md.get('payment_method') or md.get('cms_name') or '')
                    if (not method or method == 'Неизвестно') and str(md.get('yookassa_shop_id') or '').strip():
                        method = 'YooKassa'
                    ptype = md.get('payment_type')

            method = method or 'Неизвестно'

            # Агрегируем
            mref = method_agg.setdefault(method, {'count': 0, 'total': 0.0})
            mref['count'] += 1
            mref['total'] += amount

            # Тип покупки
            if ptype == 'traffic_renewal':
                tt = type_agg['traffic_topup']
            elif ptype == 'device_limit_upgrade':
                tt = type_agg['device_upgrade']
            else:
                tt = type_agg['REDACTED_CONFIG_VALUE']
            tt['count'] += 1
            tt['total'] += amount

        # Методы оплаты
        methods_list = sorted(
            ({'label': k, 'count': v['count'], 'total': v['total']} for k, v in method_agg.items()),
            key=lambda x: x['total'], reverse=True
        )

        # Типы покупок
        types_list = [
            {'key': 'REDACTED_CONFIG_VALUE',   'label': 'Подписки',          **type_agg['REDACTED_CONFIG_VALUE']},
            {'key': 'traffic_topup',  'label': 'Докупка трафика',   **type_agg['traffic_topup']},
            {'key': 'device_upgrade', 'label': 'Лимит устройств',   **type_agg['device_upgrade']},
        ]

        # Топ-10 клиентов по сумме успешных RUB-платежей за период
        top_rows = await async_query_db(
            f"""SELECT telegram_id,
                       COUNT(payment_id) AS cnt,
                       SUM(amount) AS total
                FROM payments
                WHERE status = 'succeeded'
                  AND currency = 'RUB'
                  AND telegram_id IS NOT NULL
                  AND {payments_period_w}
                GROUP BY telegram_id
                ORDER BY total DESC
                LIMIT 10""",
            (),
        )
        top_customers_raw = [
            {
                'telegram_id': int(dict(r)['telegram_id']),
                'count': int(dict(r)['cnt'] or 0),
                'total': float(dict(r)['total'] or 0),
            }
            for r in (top_rows or [])
        ]
        customer_ids = [c['telegram_id'] for c in top_customers_raw]
        customer_names: dict[int, str] = {}
        if customer_ids:
            ph = ','.join(['?'] * len(customer_ids))
            for u in (await async_query_db(
                f"SELECT telegram_id, username, real_username FROM users WHERE telegram_id IN ({ph})",
                customer_ids
            )):
                u = dict(u)
                name = u.get('username') or (u.get('real_username') or '').lstrip('@') or str(u['telegram_id'])
                customer_names[int(u['telegram_id'])] = name
        for c in top_customers_raw:
            c['name'] = customer_names.get(c['telegram_id'], str(c['telegram_id']))
        top_customers = top_customers_raw

        # ── 6. Воронка ────────────────────────────────────────────────────────
        # Все клиенты, зарегистрированные за период (или за всё время для period='all')
        since_user_clause = _date_filter_clause("u.created_at", since_sql, until_sql)
        blocked_u = "AND COALESCE(u.is_blocked, 0) = 0" if has_blocked else ""

        funnel_registered = users_new_period

        # Шаг 2: из них хоть раз создали платёж (любого статуса)
        row = await async_query_db(
            f"""SELECT COUNT(DISTINCT u.telegram_id) AS cnt
                FROM users u
                JOIN payments p ON p.telegram_id = u.telegram_id
                WHERE {since_user_clause} {blocked_u}""",
            (), one=True
        )
        funnel_attempted = (row['cnt'] if row else 0) or 0

        # Шаг 3: оплатили хоть раз (succeeded RUB)
        row = await async_query_db(
            f"""SELECT COUNT(DISTINCT u.telegram_id) AS cnt
                FROM users u
                JOIN payments p ON p.telegram_id = u.telegram_id
                WHERE {since_user_clause} {blocked_u}
                  AND p.status='succeeded' AND p.currency='RUB'""",
            (), one=True
        )
        funnel_paid = (row['cnt'] if row else 0) or 0

        # Шаг 4: сделали ≥ 2 успешных платежа
        row = await async_query_db(
            f"""SELECT COUNT(*) AS cnt FROM (
                    SELECT u.telegram_id
                    FROM users u
                    JOIN payments p ON p.telegram_id = u.telegram_id
                    WHERE {since_user_clause} {blocked_u}
                      AND p.status='succeeded' AND p.currency='RUB'
                    GROUP BY u.telegram_id
                    HAVING COUNT(p.payment_id) >= 2
                )""",
            (), one=True
        )
        funnel_repeat = (row['cnt'] if row else 0) or 0

        funnel = {
            'registered': funnel_registered,
            'attempted':  funnel_attempted,
            'paid':       funnel_paid,
            'repeat':     funnel_repeat,
        }

        try:
            return_discount = await _return_discount_stats(
                async_query_db, since_sql, succ_rows, until_sql,
            )
        except Exception:
            return_discount = {
                'available': False,
                'funnel': {
                    'offered': 0, 'notified': 0, 'consumed': 0, 'paid': 0,
                    'closed': 0, 'waiting': 0,
                },
                'money': {'revenue': 0.0, 'discount': 0.0, 'payments': 0, 'payers': 0},
            }

        return jsonify({
            'ok': True,
            'period': period,
            'period_days': days,
            'period_label': win.label,
            'period_from': win.from_day,
            'period_to': win.to_day,
            'kpi': {
                'users_total':         users_total,
                'users_new_period':    users_new_period,
                'subs_active':         subs_active,
                'subs_expired':        subs_expired,
                'subs_none':           subs_none,
                'subs_expiring_7d':    subs_expiring_7d,
                'blocked':             blocked_count,
                'trial_used':          trial_used,
                'trial_paid':          trial_paid,
                'free_renewal_used':   free_ren_used,
                'revenue_period':      round(revenue_period, 2),
                'revenue_total':       round(revenue_total, 2),
                'payments_succ_period': payments_succ_period,
                'payments_succ_total':  payments_succ_total,
                'unique_payers_period': unique_payers_period,
                'unique_payers_total':  unique_payers_total,
                'avg_check_period':    round(avg_check_period, 2),
                'arpu_period':         round(arpu_period, 2),
                # cohort_paid_count — числитель когортной конверсии:
                # сколько из users_new_period сделали платёж (когда-либо).
                'cohort_paid_count':   cohort_paid_count,
                'conversion_period':   round(conversion_period, 2),
            },
            'registrations_chart': registrations_chart,
            'revenue_chart':       revenue_chart,
            'distributions': {
                'sources':    sources,
                'sub_status': sub_status,
                'methods':    methods_list,
                'types':      types_list,
                'limits':     limits_dist,
            },
            'top_customers': top_customers,
            'funnel':        funnel,
            'return_discount': return_discount,
        })

    admin_bp.add_url_rule('/analytics',     view_func=analytics_view, endpoint='analytics')
    admin_bp.add_url_rule('/analytics/data', view_func=analytics_data, endpoint='analytics_data')
