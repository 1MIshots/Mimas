"""Создание платежа продления для внутреннего API (xuiweb → бот).

Только YooKassa и Platega. Выдача дней — существующий webhook бота.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

import db_helpers
from app_config import app_conf

from .platega import create_platega_payment_shared
from .paydex import create_paydex_payment_shared
from .yookassa import create_yookassa_payment_shared

logger = logging.getLogger(__name__)

ALLOWED_METHODS = frozenset({'yookassa', 'platega', 'paydex'})
_UNIVERSAL_METHODS = frozenset({'', 'all', 'both'})


def _as_int(raw: Any) -> int | None:
    if raw is None or raw == '':
        return None
    if isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _tariff_is_active(tariff: dict) -> bool:
    try:
        return int(tariff.get('is_active') or 0) == 1
    except (TypeError, ValueError):
        return str(tariff.get('is_active') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _tariff_allows_method(tariff: dict, method: str) -> bool:
    pm = str(tariff.get('payment_method') or '').strip().lower()
    if pm in _UNIVERSAL_METHODS:
        return True
    return pm == method


def _clean_email(raw: str) -> str:
    email = (raw or '').strip()
    if not email or '@' not in email or email.startswith('tg:'):
        return ''
    return email


def _default_return_url() -> str:
    site = (app_conf.get('website_url') or '').strip().rstrip('/')
    if site.startswith(('http://', 'https://')):
        return f'{site}/cabinet?paid=1'
    return 'https://t.me'


def _resolve_return_url(raw: str) -> tuple[str | None, str | None]:
    url = (raw or '').strip()
    if not url:
        return _default_return_url(), None
    if not url.startswith(('http://', 'https://')):
        return None, 'invalid return_url'
    if len(url) > 2048:
        return None, 'invalid return_url'
    return url, None


async def create_api_renew_payment(
    *,
    user_id: int,
    tariff_id: int,
    method: str,
    return_url: str = '',
    email: str = '',
) -> tuple[dict, int]:
    """Создаёт pending-платёж и возвращает URL оплаты.

    Флаги ``show_payment_*`` не проверяются — достаточно ключей провайдера.
    Возвращает ``(json_body, http_status)``. Подписку не выдаёт.
    """
    method = (method or '').strip().lower()
    if method not in ALLOWED_METHODS:
        return {'ok': False, 'error': 'unknown payment method'}, 400

    resolved_return, url_err = _resolve_return_url(return_url)
    if url_err or not resolved_return:
        return {'ok': False, 'error': url_err or 'invalid return_url'}, 400

    user = await db_helpers.get_user(user_id)
    if not user:
        return {'ok': False, 'error': 'client not found'}, 404
    if int(user.get('is_blocked') or 0) == 1:
        return {'ok': False, 'error': 'account blocked'}, 403

    tariff = await db_helpers.get_tariff_by_id(tariff_id)
    if not tariff:
        return {'ok': False, 'error': 'tariff not found'}, 404
    if not _tariff_is_active(tariff):
        return {'ok': False, 'error': 'tariff inactive'}, 400
    if not _tariff_allows_method(tariff, method):
        return {'ok': False, 'error': 'tariff does not allow this payment method'}, 400

    receipt_email = _clean_email(email) or _clean_email(str(user.get('email') or ''))
    original = float(tariff.get('price') or 0)
    if original <= 0:
        return {'ok': False, 'error': 'invalid amount'}, 400

    from src.return_discount import consume_for_payment
    quote_key = f'API_{user_id}_{tariff_id}_{uuid.uuid4().hex}'
    quoted = await consume_for_payment(int(user_id), original, quote_key)
    amount = float(quoted.amount)
    if amount <= 0:
        return {'ok': False, 'error': 'invalid amount'}, 400

    last_sub = await db_helpers.get_last_subscription(user_id)
    extra: dict[str, Any] = {
        'is_renewal': bool(last_sub),
        'source': 'xuiweb_api',
    }
    extra.update(quoted.meta_extra())
    if last_sub:
        extra['current_uuid'] = last_sub.get('xui_client_uuid')
        extra['current_server_id'] = last_sub.get('current_server_id')

    currency = str(tariff.get('currency') or 'RUB')
    result = None

    if method == 'yookassa':
        shop_id = str(app_conf.get('yookassa_shop_id') or '')
        secret = str(app_conf.get('yookassa_secret_key') or '')
        if not shop_id or not secret:
            return {'ok': False, 'error': 'YooKassa is not configured'}, 503
        sbp_only = str(app_conf.get('yookassa_sbp_only', '0') or '0') == '1'
        result = await create_yookassa_payment_shared(
            shop_id=shop_id,
            secret_key=secret,
            amount=amount,
            currency=currency,
            tariff=tariff,
            user_id=user_id,
            return_url=resolved_return,
            registration_type='api',
            email=receipt_email,
            sbp_only=sbp_only,
            **extra,
        )
    elif method == 'platega':
        merchant_id = str(app_conf.get('platega_merchant_id') or '')
        api_secret = str(app_conf.get('platega_api_secret') or '')
        if not merchant_id or not api_secret:
            return {'ok': False, 'error': 'Platega is not configured'}, 503
        result = await create_platega_payment_shared(
            merchant_id=merchant_id,
            api_secret=api_secret,
            amount=amount,
            tariff=tariff,
            user_id=user_id,
            return_url=resolved_return,
            registration_type='api',
            email=receipt_email,
            **extra,
        )
    elif method == 'paydex':
        secret_key = str(app_conf.get('paydex_secret_key') or '').strip()
        if not secret_key:
            return {'ok': False, 'error': 'Paydex is not configured'}, 503
        result = await create_paydex_payment_shared(
            secret_key,
            amount=amount,
            tariff=tariff,
            user_id=user_id,
            return_url=resolved_return,
            registration_type='api',
            email=receipt_email,
            **extra,
        )

    if not result:
        return {'ok': False, 'error': 'failed to create payment'}, 500

    payment_id, pay_url = result
    days = int(tariff.get('days') or 0)
    logger.info(
        f'[API-RENEW] user={user_id} method={method} tariff={tariff_id} '
        f'payment={payment_id} amount={amount}'
    )
    return {
        'ok': True,
        'payment_id': payment_id,
        'payment_url': pay_url,
        'redirect': pay_url,
        'amount': amount,
        'currency': currency,
        'tariff_id': int(tariff['id']),
        'days': days,
        'payment_method': method,
    }, 200
