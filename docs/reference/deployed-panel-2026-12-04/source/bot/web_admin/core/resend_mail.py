"""Resend API. Ключ только из .env: RESEND_API_KEY."""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

RESEND_API = 'https://api.resend.com'
_ENV_PATH = Path(__file__).resolve().parents[2] / '.env'
_MSK = ZoneInfo('Europe/Moscow')
_EMAIL_ID_RE = re.compile(r'^[0-9a-fA-F-]{8,64}$')
_ADDR_RE = re.compile(r'[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}', re.I)

LIST_TTL = 20.0
DETAIL_TTL = 300.0
METRICS_TTL = 45.0
USAGE_TTL = 45.0
TOKEN_TTL = 60.0
FREE_DAILY_LIMIT = 100
FREE_MONTHLY_LIMIT = 3000

_client: Optional[httpx.AsyncClient] = None
_client_lock = asyncio.Lock()
_list_cache: tuple[float, list, bool] | None = None
_detail_cache: dict[str, tuple[float, dict]] = {}
_metrics_cache: dict[int, tuple[float, dict]] = {}
_usage_cache: tuple[float, dict] | None = None
_usage_api_fail_until = 0.0
_token_cache: tuple[float, str] | None = None
_quota_headers: dict = {}

EVENT_LABELS = {
    'bounced': 'Отклонено',
    'canceled': 'Отменено',
    'clicked': 'Клик',
    'complained': 'Спам',
    'delivered': 'Доставлено',
    'delivery_delayed': 'Задержка',
    'failed': 'Ошибка',
    'opened': 'Открыто',
    'queued': 'В очереди',
    'scheduled': 'Запланировано',
    'sent': 'Отправлено',
    'suppressed': 'Подавлено',
}


def resend_token() -> str:
    global _token_cache
    now = time.monotonic()
    if _token_cache and (now - _token_cache[0]) < TOKEN_TTL:
        return _token_cache[1]
    load_dotenv(_ENV_PATH)
    tok = (os.getenv('RESEND_API_KEY') or '').strip()
    _token_cache = (now, tok)
    return tok


def _resend_error(payload: Any, status: int) -> str:
    if isinstance(payload, dict):
        msg = str(payload.get('message') or '').strip()
        if msg:
            return msg
        name = str(payload.get('name') or payload.get('error') or '').strip()
        if name:
            return name
    return f'Resend HTTP {status}'


def _parse_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace(' ', 'T', 1)
    if s.endswith('+00'):
        s = s + ':00'
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_msk(raw: Any) -> str:
    dt = _parse_dt(raw)
    if not dt:
        return ''
    return dt.astimezone(_MSK).strftime('%d.%m.%Y %H:%M')


def format_iso_utc(raw: Any) -> str:
    dt = _parse_dt(raw)
    if not dt:
        return ''
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def extract_emails(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        out: list[str] = []
        for item in val:
            out.extend(extract_emails(item))
        return _uniq(out)
    return _uniq(_ADDR_RE.findall(str(val)))


def _uniq(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _join_addr(val: Any) -> str:
    if val is None:
        return ''
    if isinstance(val, list):
        return ', '.join(str(x) for x in val if x)
    return str(val)


def serialize_list_item(item: dict) -> dict:
    rec = item if isinstance(item, dict) else {}
    event = str(rec.get('last_event') or '').strip().lower()
    created = rec.get('created_at') or rec.get('createdAt') or ''
    to_raw = rec.get('to')
    to_emails = extract_emails(to_raw)
    return {
        'id': str(rec.get('id') or ''),
        'from': str(rec.get('from') or ''),
        'to': _join_addr(to_raw),
        'to_emails': to_emails,
        'subject': str(rec.get('subject') or ''),
        'last_event': event,
        'last_event_label': EVENT_LABELS.get(event, event or '—'),
        'created_at': format_iso_utc(created) or str(created or ''),
        'created_msk': format_msk(created),
        'scheduled_at': str(rec.get('scheduled_at') or '') or None,
        'clients': [],
    }


def serialize_detail(item: dict) -> dict:
    rec = item if isinstance(item, dict) else {}
    base = serialize_list_item(rec)
    html = rec.get('html')
    text = rec.get('text')
    tags = rec.get('tags') if isinstance(rec.get('tags'), list) else []
    base.update({
        'html': html if isinstance(html, str) else '',
        'text': text if isinstance(text, str) else '',
        'cc': _join_addr(rec.get('cc')),
        'bcc': _join_addr(rec.get('bcc')),
        'reply_to': _join_addr(rec.get('reply_to') or rec.get('replyTo')),
        'message_id': str(rec.get('message_id') or rec.get('messageId') or ''),
        'tags': [
            {'name': str(t.get('name') or ''), 'value': str(t.get('value') or '')}
            for t in tags if isinstance(t, dict)
        ],
    })
    return base


async def _http() -> httpx.AsyncClient:
    global _client
    async with _client_lock:
        if _client is None or _client.is_closed:
            _client = httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=4.0),
                limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
                headers={'Accept': 'application/json', 'User-Agent': 'remnamodese-admin/1.0'},
            )
        return _client


def _int_header(raw: Optional[str]) -> Optional[int]:
    if raw is None or raw == '':
        return None
    try:
        return int(str(raw).split(';')[0].strip())
    except (TypeError, ValueError):
        return None


def _remember_quota_headers(resp: httpx.Response) -> None:
    h = {k.lower(): v for k, v in resp.headers.items()}
    daily = _int_header(h.get('x-resend-daily-quota'))
    monthly = _int_header(h.get('x-resend-monthly-quota'))
    if daily is not None:
        _quota_headers['daily_used'] = daily
        _quota_headers['daily_from_header'] = True
    if monthly is not None:
        _quota_headers['monthly_used'] = monthly
        _quota_headers['monthly_from_header'] = True
    rl_lim = _int_header(h.get('ratelimit-limit'))
    rl_rem = _int_header(h.get('ratelimit-remaining'))
    if rl_lim is not None:
        _quota_headers['ratelimit_limit'] = rl_lim
    if rl_rem is not None:
        _quota_headers['ratelimit_remaining'] = rl_rem


def _bucket(used: Any, limit: Any, sent: Any = None, received: Any = None, resets_at: Any = None, *, unlimited: Optional[bool] = None) -> dict:
    used_n = None if used is None else int(used or 0)
    limit_n = None if limit is None or limit == '' else int(limit)
    remaining = None
    if used_n is not None and limit_n is not None:
        remaining = max(0, limit_n - used_n)
    if unlimited is None:
        unlimited = False
    return {
        'used': used_n,
        'limit': limit_n,
        'remaining': remaining,
        'sent': None if sent is None else int(sent or 0),
        'received': None if received is None else int(received or 0),
        'resets_at': str(resets_at) if resets_at else None,
        'resets_msk': format_msk(resets_at) if resets_at else '',
        'unlimited': bool(unlimited),
    }


def _usage_from_api(payload: dict) -> dict:
    emails = payload.get('emails') if isinstance(payload.get('emails'), dict) else {}
    daily = emails.get('daily') if isinstance(emails.get('daily'), dict) else {}
    monthly = emails.get('monthly') if isinstance(emails.get('monthly'), dict) else {}
    return {
        'source': 'api',
        'daily': _bucket(
            daily.get('used'), daily.get('limit'), daily.get('sent'),
            daily.get('received'), daily.get('resets_at'),
            unlimited=daily.get('limit') is None and daily.get('used') is not None,
        ),
        'monthly': _bucket(
            monthly.get('used'), monthly.get('limit'), monthly.get('sent'),
            monthly.get('received'), monthly.get('resets_at'),
            unlimited=monthly.get('limit') is None and monthly.get('used') is not None,
        ),
    }


def _usage_from_headers() -> dict:
    daily_used = _quota_headers.get('daily_used')
    monthly_used = _quota_headers.get('monthly_used')
    free_daily = bool(_quota_headers.get('daily_from_header'))
    daily_limit = FREE_DAILY_LIMIT if free_daily and daily_used is not None else None
    monthly_limit = FREE_MONTHLY_LIMIT if free_daily and monthly_used is not None else None
    return {
        'source': 'headers' if (daily_used is not None or monthly_used is not None) else '',
        'daily': _bucket(daily_used, daily_limit),
        'monthly': _bucket(monthly_used, monthly_limit),
    }


async def get_usage() -> dict:
    global _usage_cache, _usage_api_fail_until
    now = time.monotonic()
    if _usage_cache and (now - _usage_cache[0]) < USAGE_TTL and _usage_cache[1].get('source') == 'api':
        return _usage_cache[1]
    if now < _usage_api_fail_until:
        return _usage_from_headers()
    payload, err, _status = await resend_request('GET', '/usage')
    if not err and isinstance(payload, dict) and isinstance(payload.get('emails'), dict):
        result = _usage_from_api(payload)
        _usage_cache = (now, result)
        return result
    _usage_api_fail_until = now + 120.0
    return _usage_from_headers()


async def resend_request(
    method: str,
    path: str,
    *,
    params: Optional[dict] = None,
) -> tuple[Optional[Any], Optional[str], int]:
    token = resend_token()
    if not token:
        return None, 'Добавьте RESEND_API_KEY в корневой .env', 503
    client = await _http()
    headers = {'Authorization': f'Bearer {token}'}
    url = f'{RESEND_API}{path}'
    try:
        resp = await client.request(method, url, headers=headers, params=params)
    except httpx.TimeoutException:
        return None, 'Resend не ответил (таймаут)', 504
    except httpx.RequestError as e:
        return None, f'Сеть: {e}', 502

    _remember_quota_headers(resp)

    try:
        payload = resp.json()
    except Exception:
        payload = None

    if resp.status_code == 401:
        return None, 'Ключ RESEND_API_KEY отклонён. Проверьте ключ в .env.', 401
    if resp.status_code == 403:
        return None, _resend_error(payload, 403) or 'Нет прав или не указан User-Agent.', 403
    if resp.status_code == 429:
        return None, 'Слишком много запросов к Resend. Подождите секунду.', 429
    if not resp.is_success:
        return None, _resend_error(payload, resp.status_code), resp.status_code
    return payload, None, resp.status_code


async def list_emails(limit: int = 100) -> tuple[list, bool, Optional[str], int]:
    global _list_cache
    now = time.monotonic()
    if _list_cache and (now - _list_cache[0]) < LIST_TTL:
        return _list_cache[1], _list_cache[2], None, 200
    limit = max(1, min(100, int(limit)))
    payload, err, status = await resend_request('GET', '/emails', params={'limit': limit})
    if err:
        return [], False, err, status
    raw = payload.get('data') if isinstance(payload, dict) else None
    items = [serialize_list_item(x) for x in (raw or []) if isinstance(x, dict) and x.get('id')]
    has_more = bool(payload.get('has_more')) if isinstance(payload, dict) else False
    _list_cache = (now, items, has_more)
    return items, has_more, None, 200


async def get_email(email_id: str) -> tuple[Optional[dict], Optional[str], int]:
    email_id = (email_id or '').strip()
    if not email_id or not _EMAIL_ID_RE.match(email_id):
        return None, 'Некорректный id письма', 400
    now = time.monotonic()
    hit = _detail_cache.get(email_id)
    if hit and (now - hit[0]) < DETAIL_TTL:
        return hit[1], None, 200
    payload, err, status = await resend_request('GET', f'/emails/{email_id}')
    if err:
        return None, err, status
    rec = serialize_detail(payload if isinstance(payload, dict) else {})
    _detail_cache[email_id] = (now, rec)
    if len(_detail_cache) > 200:
        oldest = sorted(_detail_cache.items(), key=lambda kv: kv[1][0])[:50]
        for key, _ in oldest:
            _detail_cache.pop(key, None)
    return rec, None, 200


def _metrics_range(days: int) -> tuple[str, str]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=max(1, days) - 1)
    return start.date().isoformat(), end.date().isoformat()


def _empty_day(period: str) -> dict:
    return {
        'period': period,
        'sent': 0,
        'delivered': 0,
        'opened': 0,
        'bounced': 0,
        'failed': 0,
    }


def _fill_series(series: list[dict], start: str, end: str) -> list[dict]:
    by = {str(r.get('period') or '')[:10]: r for r in series}
    try:
        cur = datetime.fromisoformat(start[:10]).date()
        last = datetime.fromisoformat(end[:10]).date()
    except ValueError:
        return series
    out: list[dict] = []
    while cur <= last:
        key = cur.isoformat()
        row = by.get(key) or _empty_day(key)
        row['period'] = key
        out.append(row)
        cur += timedelta(days=1)
    return out


async def get_metrics(days: int = 7) -> tuple[Optional[dict], Optional[str], int]:
    days = 30 if int(days) >= 30 else 7
    now = time.monotonic()
    hit = _metrics_cache.get(days)
    if hit and (now - hit[0]) < METRICS_TTL:
        return hit[1], None, 200
    start, end = _metrics_range(days)
    params = {
        'start_date': start,
        'end_date': end,
        'timezone': 'Europe/Moscow',
        'granularity': 'daily',
        'dimensions': 'period',
        'metrics': (
            'received,sent,delivered,failed,bounced,opened,unique_opened,'
            'clicked,unique_clicked,complained,delivery_rate,open_rate,bounce_rate'
        ),
    }
    metrics_task = resend_request('GET', '/emails/metrics', params=params)
    usage_task = get_usage()
    (payload, err, status), usage = await asyncio.gather(metrics_task, usage_task)
    if err:
        return None, err, status
    if not isinstance(usage, dict) or usage.get('source') != 'api':
        usage = _usage_from_headers()
    totals = payload.get('totals') if isinstance(payload, dict) else {}
    series = payload.get('data') if isinstance(payload, dict) else []
    parsed = [
        {
            'period': str(row.get('period') or '')[:10],
            'sent': int(row.get('sent') or 0),
            'delivered': int(row.get('delivered') or 0),
            'opened': int(row.get('unique_opened') or row.get('opened') or 0),
            'bounced': int(row.get('bounced') or 0),
            'failed': int(row.get('failed') or 0),
        }
        for row in (series or [])
        if isinstance(row, dict)
    ]
    result = {
        'days': days,
        'start_date': start,
        'end_date': end,
        'today': datetime.now(_MSK).date().isoformat(),
        'totals': totals if isinstance(totals, dict) else {},
        'series': _fill_series(parsed, start, end),
        'usage': usage if isinstance(usage, dict) else {},
    }
    result['series'].sort(key=lambda r: r['period'], reverse=True)
    _metrics_cache[days] = (now, result)
    return result, None, 200


def invalidate_list_cache() -> None:
    global _list_cache
    _list_cache = None


def invalidate_metrics_cache() -> None:
    global _usage_cache, _usage_api_fail_until
    _metrics_cache.clear()
    _usage_cache = None
    _usage_api_fail_until = 0.0
