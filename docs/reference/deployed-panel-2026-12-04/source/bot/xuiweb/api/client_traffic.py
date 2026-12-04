"""Плюс и минус гигабайтов лимита Remnawave — как кнопки в модалке клиента."""

from __future__ import annotations

import logging
from typing import Any

from .client_term import _load_user

_GIB = 1024 ** 3
_MAX_GB = 10000.0


def parse_gb(raw: Any) -> float:
    if isinstance(raw, bool) or raw is None or raw == '':
        raise ValueError('gb must be a number greater than 0')
    try:
        gb = float(raw)
    except (TypeError, ValueError):
        raise ValueError('gb must be a number greater than 0') from None
    if gb != gb or gb <= 0 or gb > _MAX_GB:
        raise ValueError('gb must be a number greater than 0')
    return gb


def _gb_bytes(gb: float) -> int:
    return int(gb * _GIB)


async def _change_limit(identifier: str, body: Any, *, add: bool) -> tuple[dict, int]:
    payload = body if isinstance(body, dict) else {}
    try:
        gb = parse_gb(payload.get('gb'))
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400

    user, err, status = await _load_user(identifier)
    if not user:
        return err, status

    from app_config import app_conf
    from remnawave.models import UpdateUserBodyDto
    from remnawave_manager import remnawave_manager_instance

    telegram_id = int(user['telegram_id'])
    try:
        await app_conf.load_settings()
        await remnawave_manager_instance._ensure_initialized()
        remna_user = await remnawave_manager_instance.get_sdk_user_for_local_record(user)
    except Exception as e:
        logging.error(f'[client_traffic] lookup {telegram_id}: {type(e).__name__}: {e}')
        return {'ok': False, 'error': 'remnawave request failed'}, 502
    if not remna_user:
        return {'ok': False, 'error': 'remnawave user not found'}, 404

    current_limit = int(getattr(remna_user, 'traffic_limit_bytes', None) or 0)
    delta = _gb_bytes(gb)
    if add:
        new_limit = current_limit + delta
    else:
        new_limit = max(0, current_limit - delta)
    try:
        await remnawave_manager_instance._sdk.users.update_user(
            UpdateUserBodyDto(id=remna_user.id, traffic_limit_bytes=new_limit)
        )
    except Exception as e:
        logging.error(f'[client_traffic] update {telegram_id}: {type(e).__name__}: {e}')
        return {'ok': False, 'error': 'remnawave request failed'}, 502

    return {
        'ok': True,
        'lookup': {'by': user['_lookup_by'], 'value': user['_lookup_value']},
        'telegram_id': telegram_id,
        'gb': gb,
        'old_limit_bytes': current_limit,
        'new_limit_bytes': new_limit,
    }, 200


async def add_traffic(identifier: str, body: Any) -> tuple[dict, int]:
    return await _change_limit(identifier, body, add=True)


async def reduce_traffic(identifier: str, body: Any) -> tuple[dict, int]:
    return await _change_limit(identifier, body, add=False)
