"""Сервисное сообщение клиенту для POST /api/client/notify/{id}.

Внешняя админка (Remnawave Admin) шлёт через бота предупреждения о нарушениях:
клиент получает их от того же бота и с того же адреса, что и остальное.
Контракт тот же, что у ручки уведомлений Bedolaga: каналы раздельно, итог по
каждому — {"sent": bool, "reason": str|None}.
"""

from __future__ import annotations

import logging
from typing import Any

from .client_info_fetch import _fetch_user_row, _get_ro_connection, parse_client_lookup

# Как у админки бота: telegram_id от 10^10 — веб-пользователь без Telegram
_SITE_ID_FROM = 10_000_000_000
_TEXT_MAX = 4096
_CHANNELS = ('telegram', 'email')


def _result(sent: bool, reason: str | None = None) -> dict[str, Any]:
    return {'sent': sent, 'reason': reason}


def _wanted_channels(raw: Any) -> list[str] | None:
    if raw is None:
        return list(_CHANNELS)
    if not isinstance(raw, list):
        return None
    out = [c for c in _CHANNELS if c in raw]
    return out if out and len(out) == len(set(raw)) else None


async def _send_telegram(telegram_id: int, text: str, parse_mode: str | None) -> dict[str, Any]:
    if telegram_id <= 0 or telegram_id >= _SITE_ID_FROM:
        return _result(False, 'no_telegram')
    try:
        from tg_sender import send_telegram_message

        await send_telegram_message(telegram_id, text, parse_mode=parse_mode)
        return _result(True)
    except Exception as e:  # заблокировал бота, удалил аккаунт, сеть
        logging.warning('[client_notify] telegram %s: %s', telegram_id, e)
        return _result(False, 'telegram_failed')


async def _send_email(email: str, subject: str, html: str) -> dict[str, Any]:
    if not email or '@' not in email:
        return _result(False, 'no_email')
    try:
        from website.email_sender import send_email

        ok = await send_email(email, subject, html)
    except Exception as e:
        logging.warning('[client_notify] email: %s', e)
        ok = False
    return _result(True) if ok else _result(False, 'email_failed')


async def notify_client(identifier: str, body: Any) -> tuple[dict, int]:
    """Возвращает (тело JSON, HTTP-код)."""
    if not isinstance(body, dict):
        return {'ok': False, 'error': 'json body is required'}, 400
    text = str(body.get('text') or '').strip()
    if not text:
        return {'ok': False, 'error': 'text is required'}, 422
    if len(text) > _TEXT_MAX:
        return {'ok': False, 'error': f'text is longer than {_TEXT_MAX}'}, 422
    channels = _wanted_channels(body.get('channels'))
    if channels is None:
        return {'ok': False, 'error': 'channels: telegram and/or email'}, 422
    parse_mode = body.get('parse_mode', 'HTML')
    if parse_mode not in ('HTML', None):
        return {'ok': False, 'error': 'parse_mode: HTML or null'}, 422

    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503
    try:
        user = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
    finally:
        await conn.close()
    if not user:
        return {'ok': False, 'error': 'client not found'}, 404

    result: dict[str, Any] = {'ok': True, 'telegram_id': int(user['telegram_id'])}
    if 'telegram' in channels:
        result['telegram'] = await _send_telegram(int(user['telegram_id']), text, parse_mode)
    if 'email' in channels:
        subject = str(body.get('email_subject') or '').strip() or 'Уведомление'
        html = str(body.get('email_html') or '').strip() or text.replace('\n', '<br>')
        result['email'] = await _send_email(str(user.get('email') or '').strip(), subject, html)
    result['sent'] = any((result.get(c) or {}).get('sent') for c in channels)
    return result, 200
