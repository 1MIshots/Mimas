"""Resend — журнал отправок и статистика в Инструментах."""
from quart import jsonify, render_template, request

from app_config import app_conf
from web_admin.async_db import async_query_db
from web_admin.core.resend_mail import (
    extract_emails,
    get_email,
    get_metrics,
    invalidate_list_cache,
    invalidate_metrics_cache,
    list_emails,
    resend_token,
)


def _client_card(row: dict) -> dict:
    username = (row.get('username') or '').strip()
    real = (row.get('real_username') or '').strip().lstrip('@')
    tid = int(row.get('telegram_id') or 0)
    name = username or (f'@{real}' if real else '') or str(tid)
    return {
        'telegram_id': tid,
        'name': name,
        'username': username,
        'real_username': real,
        'email': (row.get('email') or '').strip(),
    }


async def attach_clients(items: list) -> list:
    emails: list[str] = []
    for rec in items:
        emails.extend(rec.get('to_emails') or extract_emails(rec.get('to')))
    emails = list(dict.fromkeys(e for e in emails if e))
    if not emails:
        for rec in items:
            rec['clients'] = rec.get('clients') or []
        return items
    placeholders = ','.join('?' * len(emails))
    rows = await async_query_db(
        f"""
        SELECT telegram_id, username, real_username, email
        FROM users
        WHERE LOWER(TRIM(COALESCE(email, ''))) IN ({placeholders})
        """,
        tuple(emails),
    ) or []
    by_email = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        card = _client_card(row)
        if not card['telegram_id']:
            continue
        em = (row.get('email') or '').strip().lower()
        if em:
            by_email.setdefault(em, card)
    for rec in items:
        seen = set()
        clients = []
        for addr in rec.get('to_emails') or extract_emails(rec.get('to')):
            card = by_email.get(addr)
            if not card or card['telegram_id'] in seen:
                continue
            seen.add(card['telegram_id'])
            clients.append(card)
        rec['clients'] = clients
    return items


def attach_resend_routes(admin_bp_instance):
    @admin_bp_instance.route('/tools/resend')
    async def resend_page():
        await app_conf.load_settings()
        return await render_template(
            'resend.html',
            admin_secret_path=app_conf.get('admin_secret_path', ''),
            has_resend_key=bool(resend_token()),
        )

    @admin_bp_instance.route('/api/resend/emails')
    async def api_resend_emails():
        refresh = (request.args.get('refresh') or '').strip() in ('1', 'true', 'yes')
        if refresh:
            invalidate_list_cache()
        items, has_more, err, status = await list_emails(100)
        if err:
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        items = await attach_clients(items)
        return jsonify({'ok': True, 'emails': items, 'has_more': has_more})

    @admin_bp_instance.route('/api/resend/emails/<email_id>')
    async def api_resend_email(email_id):
        rec, err, status = await get_email(email_id)
        if err:
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        rec = (await attach_clients([rec]))[0]
        return jsonify({'ok': True, 'email': rec})

    @admin_bp_instance.route('/api/resend/metrics')
    async def api_resend_metrics():
        try:
            days = int(request.args.get('days') or 7)
        except (TypeError, ValueError):
            days = 7
        refresh = (request.args.get('refresh') or '').strip() in ('1', 'true', 'yes')
        if refresh:
            invalidate_metrics_cache()
        data, err, status = await get_metrics(days)
        if err:
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        return jsonify({'ok': True, 'metrics': data})
