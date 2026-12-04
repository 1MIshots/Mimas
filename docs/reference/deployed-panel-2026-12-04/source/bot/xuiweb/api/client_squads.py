"""Смена internal squads Remnawave: полная замена списка и добавление к текущим."""

from __future__ import annotations

import logging
import re
from typing import Any
from uuid import UUID

from .client_term import _load_user

_SPLIT_RE = re.compile(r'[,\s]+')
_MAX_SQUADS = 30


def parse_squads(body: Any) -> list[UUID]:
    payload = body if isinstance(body, dict) else {}
    raw = payload.get('squads')
    if isinstance(raw, str):
        parts = [part for part in _SPLIT_RE.split(raw.strip()) if part]
    elif isinstance(raw, list):
        parts = [str(part).strip() for part in raw if str(part).strip()]
    else:
        raise ValueError('squads required')
    if not parts:
        raise ValueError('squads required')
    if len(parts) > _MAX_SQUADS:
        raise ValueError('too many squads')

    out: list[UUID] = []
    seen: set[str] = set()
    for part in parts:
        token = part.strip().strip('{}')
        try:
            uid = UUID(token)
        except (ValueError, TypeError, AttributeError):
            raise ValueError('invalid squad uuid') from None
        key = str(uid)
        if key in seen:
            continue
        seen.add(key)
        out.append(uid)
    if not out:
        raise ValueError('squads required')
    return out


def _current_squads(remna_user) -> list[UUID]:
    out: list[UUID] = []
    seen: set[str] = set()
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


def _as_text(squads: list[UUID]) -> list[str]:
    return [str(uid) for uid in squads]


async def _apply(identifier: str, body: Any, *, replace: bool) -> tuple[dict, int]:
    try:
        requested = parse_squads(body)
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
        logging.error(f'[client_squads] lookup {telegram_id}: {type(e).__name__}: {e}')
        return {'ok': False, 'error': 'remnawave request failed'}, 502
    if not remna_user:
        return {'ok': False, 'error': 'remnawave user not found'}, 404

    previous = _current_squads(remna_user)
    if replace:
        next_squads = list(requested)
        added = [uid for uid in requested if str(uid) not in {str(item) for item in previous}]
    else:
        seen = {str(uid) for uid in previous}
        next_squads = list(previous)
        added = []
        for uid in requested:
            if str(uid) in seen:
                continue
            seen.add(str(uid))
            next_squads.append(uid)
            added.append(uid)

    if next_squads != previous:
        try:
            await remnawave_manager_instance._sdk.users.update_user(
                UpdateUserBodyDto(id=remna_user.id, active_internal_squads=next_squads)
            )
        except Exception as e:
            logging.error(f'[client_squads] update {telegram_id}: {type(e).__name__}: {e}')
            return {'ok': False, 'error': 'remnawave request failed'}, 502

    return {
        'ok': True,
        'lookup': {'by': user['_lookup_by'], 'value': user['_lookup_value']},
        'telegram_id': telegram_id,
        'mode': 'set' if replace else 'add',
        'previous_squads': _as_text(previous),
        'squads': _as_text(next_squads),
        'added': _as_text(added),
    }, 200


async def set_squads(identifier: str, body: Any) -> tuple[dict, int]:
    return await _apply(identifier, body, replace=True)


async def add_squads(identifier: str, body: Any) -> tuple[dict, int]:
    return await _apply(identifier, body, replace=False)
