"""Рекламные кампании (раздел «Продвижение»): хранение, метрики, фильтры."""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any

_AD_CAMPAIGNS_KEY = 'ad_campaigns'
NOT_PARTNER = "COALESCE(invited_by_method, '') <> 'partner'"

SOURCE_TYPES: dict[str, str] = {
    'telegram_channel': 'Telegram-канал',
    'telegram_ads': 'Telegram Ads',
    'youtube': 'YouTube',
    'instagram': 'Instagram',
    'threads': 'Threads',
    'tiktok': 'TikTok',
    'outdoor': 'Наружная реклама',
    'yandex_ads': 'Яндекс Ads',
    'google_ads': 'Google Ads',
    'referral': 'Реферальная',
    'other': 'Другое',
}

CAMPAIGN_STATUSES: dict[str, str] = {
    'active': 'Активная',
    'completed': 'Завершена',
    'archived': 'Архив',
}

SORT_OPTIONS: dict[str, str] = {
    'romi': 'ROMI',
    'cac': 'CAC (дешёвые)',
    'conv': 'Конверсия',
    'profit': 'Прибыль',
    'paid': 'Платных',
    'date': 'Дата',
}


def _parse_expense(raw: Any) -> float | None:
    if raw is None or raw == '':
        return None
    try:
        v = float(raw)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def normalize_campaign(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    try:
        tid = int(item.get('telegram_id') or 0)
    except (TypeError, ValueError):
        return None
    if tid <= 0:
        return None
    src = str(item.get('source_type') or 'other').strip()
    if src not in SOURCE_TYPES:
        src = 'other'
    status = str(item.get('status') or 'active').strip()
    if status not in CAMPAIGN_STATUSES:
        status = 'active'
    expense = _parse_expense(item.get('expense'))
    return {
        'telegram_id': tid,
        'name': str(item.get('name') or '').strip()[:120],
        'created_at': str(item.get('created_at') or '').strip(),
        'expense': expense,
        'source_type': src,
        'status': status,
        'created_by': str(item.get('created_by') or '').strip()[:64],
    }


async def load_campaigns(async_query_db) -> list[dict]:
    row = await async_query_db(
        "SELECT value FROM settings WHERE key = ?", (_AD_CAMPAIGNS_KEY,), one=True,
    )
    if not row or not row.get('value'):
        return []
    try:
        data = json.loads(row['value'])
        if not isinstance(data, list):
            return []
        out: list[dict] = []
        for item in data:
            c = normalize_campaign(item)
            if c:
                out.append(c)
        return out
    except Exception:
        return []


async def save_campaigns(async_execute_db, campaigns: list[dict]) -> None:
    payload = json.dumps(campaigns, ensure_ascii=False)
    await async_execute_db(
        """
        INSERT INTO settings (key, value, description)
        VALUES (?, ?, 'Рекламные кампании (JSON)')
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (_AD_CAMPAIGNS_KEY, payload),
    )


def user_can_see_campaign(campaign: dict, *, is_admin: bool, user_id: str) -> bool:
    if is_admin:
        return True
    owner = (campaign.get('created_by') or '').strip()
    if not owner:
        return True
    return owner == (user_id or '').strip()


def filter_campaigns_for_user(campaigns: list[dict], *, is_admin: bool, user_id: str) -> list[dict]:
    return [c for c in campaigns if user_can_see_campaign(c, is_admin=is_admin, user_id=user_id)]


def parse_period_args(args) -> dict:
    period = (args.get('period') or 'all').strip()
    date_from = (args.get('date_from') or '').strip()[:10]
    date_to = (args.get('date_to') or '').strip()[:10]
    if period not in ('7d', '30d', 'custom', 'all'):
        period = 'all'
    if period == 'custom' and (not date_from or not date_to):
        period = 'all'
    return {'period': period, 'date_from': date_from, 'date_to': date_to}


def period_sql_bounds(period_cfg: dict) -> tuple[str | None, list]:
    """Возвращает SQL-фрагмент `datetime(col) >= ? [AND datetime(col) <= ?]` и params."""
    p = period_cfg.get('period') or 'all'
    if p == '7d':
        return "datetime(?) <= datetime({col}) AND datetime({col}) <= datetime('now')", [
            (datetime.now(timezone.utc) - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S'),
        ]
    if p == '30d':
        return "datetime(?) <= datetime({col}) AND datetime({col}) <= datetime('now')", [
            (datetime.now(timezone.utc) - timedelta(days=30)).strftime('%Y-%m-%d %H:%M:%S'),
        ]
    if p == 'custom':
        df, dt = period_cfg.get('date_from'), period_cfg.get('date_to')
        return (
            "datetime({col}) >= datetime(?) AND datetime({col}) <= datetime(?, '+1 day')",
            [f'{df} 00:00:00', f'{dt} 23:59:59'],
        )
    return None, []


def _apply_col(clause: str | None, col: str) -> str | None:
    if not clause:
        return None
    return clause.format(col=col)


def build_user_period_filter(period_cfg: dict) -> tuple[str, list]:
    clause, params = period_sql_bounds(period_cfg)
    if not clause:
        return '', []
    return f" AND {_apply_col(clause, 'u.created_at')}", list(params)


def compute_financials(revenue: float, paid_users: int, expense: float | None) -> dict:
    revenue = float(revenue or 0)
    paid_users = int(paid_users or 0)
    if expense is None or expense <= 0:
        return {
            'expense': None,
            'cac': None,
            'profit': None,
            'romi': None,
            'avg_check': revenue / paid_users if paid_users else None,
            'has_expense': False,
        }
    expense = float(expense)
    profit = revenue - expense
    cac = expense / paid_users if paid_users else None
    romi = (profit / expense * 100.0) if expense > 0 else None
    return {
        'expense': expense,
        'cac': cac,
        'profit': profit,
        'romi': romi,
        'avg_check': revenue / paid_users if paid_users else None,
        'has_expense': True,
    }


def romi_bar_width(romi: float | None) -> tuple[float, str]:
    """Ширина полоски (0–100) и класс is-pos / is-neg."""
    if romi is None:
        return 0.0, 'is-neutral'
    if romi >= 0:
        return min(100.0, romi), 'is-pos'
    return min(100.0, abs(romi)), 'is-neg'


async def aggregate_campaign_stats(
    async_query_db,
    tids: list[int],
    period_cfg: dict,
) -> dict[int, dict]:
    if not tids:
        return {}

    placeholders = ','.join(['?'] * len(tids))
    params_base = tuple(tids)
    out: dict[int, dict] = {
        int(t): {
            'invited': 0, 'paid_users': 0, 'total_payments': 0, 'revenue': 0.0,
            'renewals_2': 0, 'renewals_3': 0, 'median_days_to_pay': None,
        }
        for t in tids
    }

    user_period = _apply_col(period_sql_bounds(period_cfg)[0], 'u.created_at')
    user_params = period_sql_bounds(period_cfg)[1]
    user_extra = f' AND {user_period}' if user_period else ''

    rows = await async_query_db(
        f"""
        SELECT u.invited_by AS pid, COUNT(*) AS c
          FROM users u
         WHERE u.invited_by IN ({placeholders})
           AND {NOT_PARTNER}
           AND COALESCE(u.is_blocked, 0) = 0
           {user_extra}
         GROUP BY u.invited_by
        """,
        params_base + tuple(user_params),
    ) or []
    for r in rows:
        pid = int(r['pid'])
        if pid in out:
            out[pid]['invited'] = int(r['c'] or 0)

    pay_period = _apply_col(period_sql_bounds(period_cfg)[0], 'p.created_at')
    pay_params = period_sql_bounds(period_cfg)[1]
    pay_extra = f' AND {pay_period}' if pay_period else ''

    rows = await async_query_db(
        f"""
        SELECT u.invited_by AS pid,
               COUNT(DISTINCT u.telegram_id) AS paid_users,
               COUNT(p.payment_id) AS total_payments,
               COALESCE(SUM(p.amount), 0) AS revenue
          FROM payments p
          JOIN users u ON u.telegram_id = p.telegram_id
         WHERE u.invited_by IN ({placeholders})
           AND COALESCE(u.invited_by_method, '') <> 'partner'
           AND p.status = 'succeeded'
           {pay_extra}
         GROUP BY u.invited_by
        """,
        params_base + tuple(pay_params),
    ) or []
    for r in rows:
        pid = int(r['pid'])
        if pid in out:
            out[pid]['paid_users'] = int(r['paid_users'] or 0)
            out[pid]['total_payments'] = int(r['total_payments'] or 0)
            out[pid]['revenue'] = float(r['revenue'] or 0)

    ref_filter = f"""
        u.invited_by IN ({placeholders})
        AND {NOT_PARTNER}
        AND COALESCE(u.is_blocked, 0) = 0
    """
    if user_period:
        ref_filter += f' AND {user_period}'

    renew_rows = await async_query_db(
        f"""
        SELECT u.invited_by AS pid,
               SUM(CASE WHEN pc.cnt >= 2 THEN 1 ELSE 0 END) AS r2,
               SUM(CASE WHEN pc.cnt >= 3 THEN 1 ELSE 0 END) AS r3
          FROM users u
          JOIN (
            SELECT telegram_id, COUNT(*) AS cnt
              FROM payments
             WHERE status = 'succeeded'
             GROUP BY telegram_id
          ) pc ON pc.telegram_id = u.telegram_id
         WHERE {ref_filter}
         GROUP BY u.invited_by
        """,
        params_base + tuple(user_params),
    ) or []
    for r in renew_rows:
        pid = int(r['pid'])
        if pid in out:
            out[pid]['renewals_2'] = int(r['r2'] or 0)
            out[pid]['renewals_3'] = int(r['r3'] or 0)

    median_rows = await async_query_db(
        f"""
        SELECT u.invited_by AS pid,
               fp.first_pay,
               u.created_at AS reg_at
          FROM users u
          JOIN (
            SELECT telegram_id, MIN(created_at) AS first_pay
              FROM payments
             WHERE status = 'succeeded'
             GROUP BY telegram_id
          ) fp ON fp.telegram_id = u.telegram_id
         WHERE {ref_filter}
        """,
        params_base + tuple(user_params),
    ) or []
    by_pid: dict[int, list[float]] = {}
    for r in median_rows:
        pid = int(r['pid'])
        try:
            reg = datetime.fromisoformat(str(r['reg_at']).replace('Z', '+00:00'))
            fp = datetime.fromisoformat(str(r['first_pay']).replace('Z', '+00:00'))
            if reg.tzinfo is None:
                reg = reg.replace(tzinfo=timezone.utc)
            if fp.tzinfo is None:
                fp = fp.replace(tzinfo=timezone.utc)
            days = max(0.0, (fp - reg).total_seconds() / 86400.0)
            by_pid.setdefault(pid, []).append(days)
        except (TypeError, ValueError):
            continue
    for pid, days_list in by_pid.items():
        if pid in out and days_list:
            s = sorted(days_list)
            n = len(s)
            med = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0
            out[pid]['median_days_to_pay'] = round(med, 1)

    return out


def enrich_campaign(
    campaign: dict,
    stats: dict,
    *,
    username: str | None = None,
    user_exists: bool = True,
    is_blocked: int = 0,
    links: dict | None = None,
) -> dict:
    invited = int(stats.get('invited') or 0)
    paid_users = int(stats.get('paid_users') or 0)
    revenue = float(stats.get('revenue') or 0)
    conv = (paid_users / invited * 100.0) if invited else 0.0
    fin = compute_financials(revenue, paid_users, campaign.get('expense'))
    bar_w, bar_cls = romi_bar_width(fin.get('romi'))
    return {
        **campaign,
        'username': username,
        'user_exists': user_exists,
        'is_blocked': is_blocked,
        'invited': invited,
        'paid_users': paid_users,
        'total_payments': int(stats.get('total_payments') or 0),
        'revenue': revenue,
        'conv': conv,
        'renewals_2': int(stats.get('renewals_2') or 0),
        'renewals_3': int(stats.get('renewals_3') or 0),
        'median_days_to_pay': stats.get('median_days_to_pay'),
        'links': links or {},
        **fin,
        'romi_bar_width': bar_w,
        'romi_bar_class': bar_cls,
        'source_label': SOURCE_TYPES.get(campaign.get('source_type') or 'other', 'Другое'),
        'status_label': CAMPAIGN_STATUSES.get(campaign.get('status') or 'active', 'Активная'),
    }


def apply_list_filters(campaigns: list[dict], args) -> list[dict]:
    status = (args.get('status') or '').strip()
    source = (args.get('source') or '').strip()
    result = (args.get('result') or '').strip()

    out = campaigns
    if status and status in CAMPAIGN_STATUSES:
        out = [c for c in out if (c.get('status') or 'active') == status]
    if source and source in SOURCE_TYPES:
        out = [c for c in out if (c.get('source_type') or 'other') == source]
    if result == 'profitable':
        out = [c for c in out if c.get('has_expense') and (c.get('profit') or 0) > 0]
    elif result == 'unprofitable':
        out = [c for c in out if c.get('has_expense') and (c.get('profit') or 0) < 0]
    return out


def sort_campaigns(campaigns: list[dict], sort_key: str) -> list[dict]:
    sk = sort_key if sort_key in SORT_OPTIONS else 'romi'

    if sk == 'romi':
        return sorted(
            campaigns,
            key=lambda c: (
                0 if c.get('has_expense') else 1,
                -(float(c.get('romi') if c.get('romi') is not None else -1e18)),
                -(c.get('revenue') or 0),
            ),
        )

    def _cac_key(c):
        if not c.get('has_expense') or not c.get('paid_users'):
            return 1e18
        return float(c.get('cac') or 1e17)

    sorters = {
        'cac': lambda c: (_cac_key(c), -(c.get('paid_users') or 0)),
        'conv': lambda c: (-(c.get('conv') or 0), -(c.get('paid_users') or 0)),
        'profit': lambda c: (
            0 if c.get('has_expense') else 1,
            -(float(c.get('profit') if c.get('profit') is not None else -1e18)),
            -(c.get('revenue') or 0),
        ),
        'paid': lambda c: (-(c.get('paid_users') or 0), -(c.get('revenue') or 0)),
        'date': lambda c: (c.get('created_at') or ''),
    }
    key_fn = sorters.get(sk, sorters['profit'])
    return sorted(campaigns, key=key_fn, reverse=(sk == 'date'))


def build_global_kpi(campaigns: list[dict]) -> dict:
    total_expense = sum(c['expense'] for c in campaigns if c.get('expense') is not None)
    has_any_expense = any(c.get('has_expense') for c in campaigns)
    revenue = sum(c.get('revenue') or 0 for c in campaigns)
    paid = sum(c.get('paid_users') or 0 for c in campaigns)
    profit = revenue - total_expense if has_any_expense else None
    avg_cac = total_expense / paid if has_any_expense and paid else None
    return {
        'campaigns': len(campaigns),
        'invited': sum(c.get('invited') or 0 for c in campaigns),
        'paid_users': paid,
        'revenue': revenue,
        'expense': total_expense if has_any_expense else None,
        'profit': profit,
        'avg_cac': avg_cac,
    }


def campaigns_to_csv(campaigns: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=';')
    w.writerow([
        'Название', 'Telegram ID', 'Источник', 'Статус', 'Расход ₽', 'Доход ₽',
        'Прибыль ₽', 'ROMI %', 'CAC ₽', 'Привлечено', 'Платных', 'Конверсия %',
        'Средний чек ₽', 'Продления 2+', 'Продления 3+', 'Медиана до оплаты (дн)',
        'Создана',
    ])
    for c in campaigns:
        w.writerow([
            c.get('name') or '',
            c.get('telegram_id') or '',
            c.get('source_label') or '',
            c.get('status_label') or '',
            '' if c.get('expense') is None else f"{c.get('expense'):.2f}",
            f"{(c.get('revenue') or 0):.2f}",
            '' if not c.get('has_expense') else f"{(c.get('profit') or 0):.2f}",
            '' if not c.get('has_expense') else f"{(c.get('romi') or 0):.1f}",
            '' if c.get('cac') is None else f"{c.get('cac'):.2f}",
            c.get('invited') or 0,
            c.get('paid_users') or 0,
            f"{(c.get('conv') or 0):.1f}",
            '' if c.get('avg_check') is None else f"{c.get('avg_check'):.2f}",
            c.get('renewals_2') or 0,
            c.get('renewals_3') or 0,
            '' if c.get('median_days_to_pay') is None else c.get('median_days_to_pay'),
            (c.get('created_at') or '')[:10],
        ])
    return buf.getvalue()
