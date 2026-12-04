"""Объединение двух клиентов в один итоговый аккаунт.

Не использует purge_user_record: платежи, промокоды, приглашения и партнёрский
баланс переносятся на выбранный telegram_id, а не обнуляются.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from loguru import logger

from db_helpers import utc_now_iso
from web_admin.core.dates import subscription_end_to_utc_iso
from web_admin.core.user_delete import purge_devices_by_client_uuid

_MSK = timezone(timedelta(hours=3))
_merge_lock = asyncio.Lock()

REGTYPE_LABELS = {
    'telegram': 'Telegram',
    'bot': 'Telegram',
    'site': 'Сайт',
    'api': 'API',
}


class MergeError(Exception):
    """Ожидаемая ошибка объединения (400)."""


def _parse_dt(value: Any, *, naive_as_msk: bool = False) -> Optional[datetime]:
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except (ValueError, TypeError):
            try:
                dt = datetime.strptime(raw[:19], '%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_MSK if naive_as_msk else timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_end(value: Any) -> Optional[datetime]:
    iso = subscription_end_to_utc_iso(value)
    return _parse_dt(iso, naive_as_msk=False) if iso else None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _remaining_seconds(end: Optional[datetime], now: datetime) -> int:
    if not end:
        return 0
    sec = int((end - now).total_seconds())
    return sec if sec > 0 else 0


def _fmt_remaining(seconds: int) -> str:
    if seconds <= 0:
        return 'истекла'
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts: List[str] = []
    if days:
        parts.append(f'{days} дн.')
    if hours:
        parts.append(f'{hours} ч.')
    if mins and not days:
        parts.append(f'{mins} мин.')
    return ' '.join(parts) or 'меньше минуты'


def _bytes_to_gb(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return 0.0
    return round(n / (1024 ** 3), 3)


def _gb_to_bytes(gb: Any) -> int:
    try:
        n = float(gb)
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    return int(n * (1024 ** 3))


def _traffic_label(limit_bytes: Optional[int]) -> str:
    if limit_bytes is None:
        return '—'
    if int(limit_bytes) <= 0:
        return 'безлимит'
    gb = _bytes_to_gb(limit_bytes) or 0
    if gb >= 10:
        return f'{gb:.0f} ГБ'
    return f'{gb:g} ГБ'


def _regtype_label(value: Any) -> str:
    raw = (str(value or 'telegram')).strip().lower() or 'telegram'
    return REGTYPE_LABELS.get(raw, raw)


def _limit_ip_label(value: Any) -> str:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        n = 0
    return '∞' if n <= 0 else str(n)


def _pick(left: Dict[str, Any], right: Dict[str, Any], side: int) -> Dict[str, Any]:
    return left if int(side) == 1 else right


def _min_created(*values: Any) -> Optional[datetime]:
    parsed = [d for d in (_parse_dt(v, naive_as_msk=False) for v in values) if d]
    return min(parsed) if parsed else None


def _later_end(*values: Optional[datetime]) -> Optional[datetime]:
    present = [d for d in values if d]
    return max(present) if present else None


def _squads_from_rw(rw: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for sq in getattr(rw, 'active_internal_squads', None) or []:
        uid = getattr(sq, 'internal_squad_uuid', None) or getattr(sq, 'uuid', None) or getattr(sq, 'id', None)
        name = getattr(sq, 'name', None) or getattr(sq, 'tag', None)
        if uid or name:
            out.append({
                'uuid': str(uid) if uid else '',
                'name': str(name or uid or 'сквад'),
            })
    return out


def _squads_label(items: Optional[List[Dict[str, Any]]]) -> str:
    if not items:
        return 'не назначен'
    parts = []
    for it in items:
        name = (it.get('name') or '').strip()
        uid = (it.get('uuid') or '').strip()
        if name and uid and name != uid:
            parts.append(name)
        elif name:
            parts.append(name)
        elif uid:
            parts.append(uid[:8] + '…')
        else:
            continue
    return ', '.join(parts) if parts else 'не назначен'


async def _renewal_squad_info() -> Dict[str, Any]:
    """Настройка «UUID внутреннего сквада при продлении» — не сквад исходных клиентов."""
    from app_config import app_conf
    from remnawave_manager import remnawave_manager_instance

    await app_conf.load_settings()
    raw = (app_conf.get('remnawave_default_internal_squad_uuid') or '').strip()
    uuids = [s.strip() for s in raw.replace(';', ',').split(',') if s.strip()]
    names_by_uuid: Dict[str, str] = {}
    try:
        squads = await remnawave_manager_instance.get_internal_squads() or []
        for sq in squads:
            uid = str(sq.get('uuid') or '').strip()
            if uid:
                names_by_uuid[uid] = str(sq.get('name') or uid)
    except Exception as e:
        logger.warning(f'[MERGE] get_internal_squads: {e}')
    items = [{'uuid': u, 'name': names_by_uuid.get(u) or u} for u in uuids]
    return {
        'setting_key': 'remnawave_default_internal_squad_uuid',
        'setting_label': 'UUID внутреннего сквада при продлении',
        'uuids': uuids,
        'items': items,
        'label': _squads_label(items) if items else 'не задан в настройках Remnawave',
        'note': (
            'При платном продлении и покупке ГБ берётся именно эта настройка, '
            'а не сквад исходных клиентов.'
        ),
    }


def _snapshot_for_log(card: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'telegram_id': card.get('telegram_id'),
        'username': card.get('username'),
        'real_username': card.get('real_username'),
        'email': card.get('email'),
        'uuid': card.get('uuid'),
        'short_uuid': card.get('short_uuid'),
        'remnawave_user_id': card.get('remnawave_user_id'),
        'remnawave_username': card.get('remnawave_username'),
        'REDACTED_CONFIG_VALUE_end': card.get('REDACTED_CONFIG_VALUE_end'),
        'remaining': card.get('remaining_label'),
        'traffic_limit': card.get('traffic_limit_label'),
        'traffic_used_gb': card.get('traffic_used_gb'),
        'limit_ip': card.get('limit_ip'),
        'registration_type': card.get('registration_type'),
        'created_at': card.get('created_at'),
        'partner_balance_rub': card.get('partner_balance_rub'),
        'partner_ref_code': card.get('partner_ref_code'),
        'payments_count': card.get('payments_count'),
        'payments_succeeded_sum': card.get('payments_succeeded_sum'),
        'promo_codes': card.get('promo_codes'),
        'invitees_count': card.get('invitees_count'),
        'invited_by': card.get('invited_by'),
        'is_blocked': card.get('is_blocked'),
        'is_trial_used': card.get('is_trial_used'),
        'squads': card.get('squads'),
    }


async def _fetch_remnawave(user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try_fetch = (
        user.get('xui_client_uuid')
        or user.get('remnawave_short_uuid')
        or user.get('remnawave_username')
        or user.get('remnawave_user_id')
    )
    if not try_fetch:
        return None
    try:
        from app_config import app_conf
        from remnawave_manager import remnawave_manager_instance

        await app_conf.load_settings()
        await remnawave_manager_instance._ensure_initialized()
        rw = await remnawave_manager_instance.get_sdk_user_for_local_record(user)
        if not rw:
            return None
        vless = getattr(rw, 'vless_uuid', None)
        ut = getattr(rw, 'user_traffic', None)
        used = None
        if ut is not None:
            used = getattr(ut, 'used_traffic_bytes', None)
        return {
            'id': getattr(rw, 'id', None),
            'uuid': str(vless) if vless is not None else None,
            'short_uuid': getattr(rw, 'short_uuid', None),
            'username': getattr(rw, 'username', None),
            'email': getattr(rw, 'email', None),
            'status': getattr(rw, 'status', None),
            'expire_at': getattr(rw, 'expire_at', None),
            'traffic_limit_bytes': getattr(rw, 'traffic_limit_bytes', None),
            'used_traffic_bytes': used,
            'telegram_id': getattr(rw, 'telegram_id', None),
            'squads': _squads_from_rw(rw),
        }
    except Exception as e:
        logger.warning(f"[MERGE] Remnawave lookup failed for {user.get('telegram_id')}: {e}")
        return None


async def load_merge_source(telegram_id: int) -> Dict[str, Any]:
    from web_admin.async_db import async_query_db, get_table_columns_cached

    try:
        tid = int(telegram_id)
    except (TypeError, ValueError) as e:
        raise MergeError('Укажите корректный ID клиента') from e
    if tid <= 0:
        raise MergeError('Укажите корректный ID клиента')

    row = await async_query_db(
        'SELECT * FROM users WHERE telegram_id = ?',
        (tid,),
        one=True,
    )
    if not row:
        cols = await get_table_columns_cached('users')
        if 'remnawave_user_id' in cols:
            row = await async_query_db(
                'SELECT * FROM users WHERE remnawave_user_id = ?',
                (tid,),
                one=True,
            )
    if not row:
        raise MergeError(f'Клиент {tid} не найден')

    user = dict(row)
    now = datetime.now(timezone.utc)
    end = _parse_end(user.get('REDACTED_CONFIG_VALUE_end_date'))
    rem_sec = _remaining_seconds(end, now)
    remna = await _fetch_remnawave(user)

    uuid = (
        (remna or {}).get('uuid')
        or user.get('xui_client_uuid')
        or ''
    )
    uuid = str(uuid).strip() if uuid else ''
    short_uuid = (
        (remna or {}).get('short_uuid')
        or user.get('remnawave_short_uuid')
        or ''
    )
    traffic_limit_bytes = None
    if remna and remna.get('traffic_limit_bytes') is not None:
        try:
            traffic_limit_bytes = int(remna['traffic_limit_bytes'] or 0)
        except (TypeError, ValueError):
            traffic_limit_bytes = 0
    used_bytes = (remna or {}).get('used_traffic_bytes')
    try:
        used_gb = _bytes_to_gb(used_bytes) if used_bytes is not None else None
    except Exception:
        used_gb = None

    payments = await async_query_db(
        'SELECT COUNT(*) AS c, '
        'COALESCE(SUM(CASE WHEN status = ? THEN amount ELSE 0 END), 0) AS succeeded_sum, '
        'COALESCE(SUM(CASE WHEN status = ? THEN 1 ELSE 0 END), 0) AS succeeded_count '
        'FROM payments WHERE telegram_id = ?',
        ('succeeded', 'succeeded', user['telegram_id']),
        one=True,
    ) or {}
    promo_rows = await async_query_db(
        'SELECT code, used_at FROM promo_redemptions WHERE telegram_id = ? ORDER BY used_at DESC',
        (user['telegram_id'],),
    ) or []
    invitees = await async_query_db(
        'SELECT COUNT(*) AS c FROM users WHERE invited_by = ?',
        (user['telegram_id'],),
        one=True,
    ) or {}

    created = _parse_dt(user.get('created_at'), naive_as_msk=False)
    try:
        partner_balance = float(user.get('partner_balance_rub') or 0)
    except (TypeError, ValueError):
        partner_balance = 0.0
    try:
        limit_ip = int(user.get('limit_ip') or 0)
    except (TypeError, ValueError):
        limit_ip = 0

    email = (user.get('email') or '').strip() or None
    regtype = (user.get('registration_type') or 'telegram').strip() or 'telegram'
    tg = (user.get('real_username') or '').strip().lstrip('@')
    squads = (remna or {}).get('squads') or []
    renewal_squad = await _renewal_squad_info()

    return {
        'telegram_id': int(user['telegram_id']),
        'username': (user.get('username') or '').strip() or None,
        'real_username': f'@{tg}' if tg else None,
        'email': email,
        'uuid': uuid or None,
        'short_uuid': str(short_uuid).strip() or None,
        'remnawave_user_id': user.get('remnawave_user_id') or (remna or {}).get('id'),
        'remnawave_username': (
            ((remna or {}).get('username') or user.get('remnawave_username') or '').strip() or None
        ),
        'xui_client_email': user.get('xui_client_email'),
        'REDACTED_CONFIG_VALUE_end': _iso(end),
        'remaining_seconds': rem_sec,
        'remaining_label': _fmt_remaining(rem_sec),
        'expired': rem_sec <= 0,
        'traffic_limit_bytes': traffic_limit_bytes,
        'traffic_limit_gb': _bytes_to_gb(traffic_limit_bytes) if traffic_limit_bytes is not None else None,
        'traffic_limit_label': _traffic_label(traffic_limit_bytes),
        'traffic_used_gb': used_gb,
        'limit_ip': limit_ip,
        'limit_ip_label': _limit_ip_label(limit_ip),
        'registration_type': regtype,
        'registration_type_label': _regtype_label(regtype),
        'created_at': _iso(created) if created else None,
        'partner_balance_rub': round(partner_balance, 2),
        'partner_ref_code': (user.get('partner_ref_code') or '').strip() or None,
        'partner_percent_rub': user.get('partner_percent_rub'),
        'payments_count': int(payments.get('c') or 0),
        'payments_succeeded_count': int(payments.get('succeeded_count') or 0),
        'payments_succeeded_sum': round(float(payments.get('succeeded_sum') or 0), 2),
        'promo_codes': [r.get('code') for r in promo_rows if r.get('code')],
        'promo_count': len(promo_rows),
        'invitees_count': int(invitees.get('c') or 0),
        'invited_by': user.get('invited_by'),
        'invited_by_method': user.get('invited_by_method'),
        'is_blocked': int(user.get('is_blocked') or 0),
        'is_trial_used': int(user.get('is_trial_used') or 0),
        'free_renewal_used': int(user.get('free_renewal_used') or 0),
        'is_active': int(user.get('is_active') if user.get('is_active') is not None else 1),
        'show_partner_program_button': user.get('show_partner_program_button'),
        'user_tag': user.get('user_tag'),
        'pinned': int(user.get('pinned') or 0),
        'squads': squads,
        'squads_label': _squads_label(squads),
        'renewal_squad': renewal_squad,
        '_raw': user,
        '_remna': remna,
    }


def _side(value: Any, field: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError) as e:
        raise MergeError(f'Не выбрано поле: {field}') from e
    if n not in (1, 2):
        raise MergeError(f'Некорректный выбор: {field}')
    return n


def _merge_inviter(keep_src: Dict[str, Any], drop_src: Dict[str, Any], keep_tg: int, drop_tg: int):
    """Кто пригласил и способ — одной парой. Сначала у выбранного TG ID, иначе у второго."""
    blocked = {keep_tg, drop_tg}

    def usable(card: Dict[str, Any]):
        raw = card.get('invited_by')
        try:
            inviter = int(raw) if raw not in (None, '') else None
        except (TypeError, ValueError):
            inviter = None
        if inviter is None or inviter in blocked:
            return None, None
        method = (card.get('invited_by_method') or '').strip() or None
        return inviter, method

    inviter, method = usable(keep_src)
    if inviter is None:
        inviter, method = usable(drop_src)
    return inviter, method


def _panel_tag_for_merge(left: Dict[str, Any], right: Dict[str, Any]) -> Optional[str]:
    """Оплата у любого из двух — PAID, иначе использованный триал — TRIAL."""
    from src.panel_tags import paid_tag, trial_tag

    paid_n = int(left.get('payments_succeeded_count') or 0) + int(right.get('payments_succeeded_count') or 0)
    if paid_n > 0:
        return paid_tag()
    if left.get('is_trial_used') or right.get('is_trial_used'):
        return trial_tag()
    return None


def compute_merge_preview(
    left: Dict[str, Any],
    right: Dict[str, Any],
    choices: Dict[str, Any],
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    keep_tg_side = _side(choices.get('keep_telegram_id_from', 1), 'TG ID')
    uuid_side = _side(choices.get('keep_uuid_from', 1), 'UUID')
    username_side = _side(choices.get('keep_rw_username_from', 1), 'Username')
    email_side = _side(choices.get('keep_email_from', 1), 'email')
    limit_side = _side(choices.get('keep_limit_ip_from', 1), 'лимит устройств')
    regtype_side = _side(choices.get('keep_regtype_from', 1), 'regtype')
    days_side = _side(choices.get('days_from', 1), 'дни')
    merge_days = bool(choices.get('merge_days')) if 'merge_days' in choices else True
    traffic_mode = str(choices.get('traffic_mode') or 'from1').strip().lower()
    if traffic_mode not in ('from1', 'from2', 'sum', 'custom'):
        raise MergeError('Некорректный режим трафика')

    keep_src = _pick(left, right, keep_tg_side)
    uuid_src = _pick(left, right, uuid_side)
    username_src = _pick(left, right, username_side)
    email_src = _pick(left, right, email_side)
    limit_src = _pick(left, right, limit_side)
    regtype_src = _pick(left, right, regtype_side)
    days_src = _pick(left, right, days_side)

    keep_tg = int(keep_src['telegram_id'])
    drop_tg = int(right['telegram_id'] if keep_tg == int(left['telegram_id']) else left['telegram_id'])

    end_l = _parse_dt(left.get('REDACTED_CONFIG_VALUE_end'))
    end_r = _parse_dt(right.get('REDACTED_CONFIG_VALUE_end'))
    rem_l = _remaining_seconds(end_l, now)
    rem_r = _remaining_seconds(end_r, now)
    if merge_days:
        summed = rem_l + rem_r
        if summed > 0:
            new_end = now + timedelta(seconds=summed)
        else:
            new_end = _later_end(end_l, end_r)
        days_note = (
            f"{left['telegram_id']}: {_fmt_remaining(rem_l)} + "
            f"{right['telegram_id']}: {_fmt_remaining(rem_r)}"
        )
    else:
        new_end = _parse_dt(days_src.get('REDACTED_CONFIG_VALUE_end'))
        days_note = f"срок от {days_src['telegram_id']}"

    new_rem = _remaining_seconds(new_end, now)

    lim_l = left.get('traffic_limit_bytes')
    lim_r = right.get('traffic_limit_bytes')
    custom_gb = choices.get('traffic_custom_gb')
    if traffic_mode == 'from1':
        new_limit_bytes = lim_l
        traffic_note = f"лимит от {left['telegram_id']}"
    elif traffic_mode == 'from2':
        new_limit_bytes = lim_r
        traffic_note = f"лимит от {right['telegram_id']}"
    elif traffic_mode == 'sum':
        if lim_l is None and lim_r is None:
            new_limit_bytes = None
        elif (lim_l is not None and int(lim_l) <= 0) or (lim_r is not None and int(lim_r) <= 0):
            new_limit_bytes = 0
        else:
            new_limit_bytes = int(lim_l or 0) + int(lim_r or 0)
        traffic_note = 'сумма лимитов (безлимит + число = безлимит)'
    else:
        raw = str(custom_gb if custom_gb is not None else '').strip().replace(',', '.')
        if raw in ('', '.', '-'):
            new_limit_bytes = None
            traffic_note = 'введите число ГБ'
        else:
            try:
                gb = float(raw)
            except (TypeError, ValueError) as e:
                raise MergeError('Укажите число ГБ для начисления трафика') from e
            if gb < 0:
                raise MergeError('Трафик не может быть отрицательным')
            new_limit_bytes = _gb_to_bytes(gb)
            traffic_note = f'своё значение: {gb:g} ГБ' if gb > 0 else 'своё значение: безлимит'

    partner_sum = round(
        float(left.get('partner_balance_rub') or 0) + float(right.get('partner_balance_rub') or 0),
        2,
    )
    keep_code = (keep_src.get('partner_ref_code') or '').strip()
    drop_src = right if keep_tg == int(left['telegram_id']) else left
    partner_code = keep_code or (drop_src.get('partner_ref_code') or '').strip() or None

    created = _min_created(left.get('created_at'), right.get('created_at'))

    promo = []
    seen = set()
    for card in (left, right):
        for code in card.get('promo_codes') or []:
            if code and code not in seen:
                seen.add(code)
                promo.append(code)

    invitees_total = int(left.get('invitees_count') or 0) + int(right.get('invitees_count') or 0)
    if left.get('invited_by') == right.get('telegram_id'):
        invitees_total = max(0, invitees_total - 1)
    if right.get('invited_by') == left.get('telegram_id'):
        invitees_total = max(0, invitees_total - 1)

    invited_by, invited_by_method = _merge_inviter(keep_src, drop_src, keep_tg, drop_tg)

    warnings: List[str] = []
    if not uuid_src.get('uuid'):
        warnings.append('У выбранного UUID-аккаунта нет подписки Remnawave')
    keep_uuid = (uuid_src.get('uuid') or '').strip()
    drop_uuid = (drop_src.get('uuid') or '').strip()
    if keep_uuid and drop_uuid and keep_uuid != drop_uuid:
        warnings.append(
            'Оба клиента в Remnawave удаляются. Итоговый создаётся заново '
            'с выбранным UUID и username. Устройства второго UUID пропадут'
        )
    elif keep_uuid:
        warnings.append('Клиент в Remnawave пересоздаётся с выбранным UUID и username')
    keep_rw_name = (username_src.get('remnawave_username') or '').strip()
    uuid_rw_name = (uuid_src.get('remnawave_username') or '').strip()
    if keep_rw_name and uuid_rw_name and keep_rw_name != uuid_rw_name:
        warnings.append(
            f'Username итогового клиента: {keep_rw_name}'
        )
    if not keep_rw_name:
        warnings.append('У выбранного Username нет имени в Remnawave — панель не переименуем')
    if keep_src.get('is_blocked') or drop_src.get('is_blocked'):
        warnings.append('Один из аккаунтов заблокирован — итоговый наследует статус выбранного TG ID')

    result = {
        'telegram_id': keep_tg,
        'drop_telegram_id': drop_tg,
        'username': keep_src.get('username'),
        'real_username': keep_src.get('real_username'),
        'email': email_src.get('email'),
        'uuid': uuid_src.get('uuid'),
        'short_uuid': uuid_src.get('short_uuid'),
        'remnawave_user_id': uuid_src.get('remnawave_user_id'),
        'remnawave_username': username_src.get('remnawave_username'),
        'xui_client_email': uuid_src.get('xui_client_email') or email_src.get('email'),
        'REDACTED_CONFIG_VALUE_end': _iso(new_end),
        'remaining_seconds': new_rem,
        'remaining_label': _fmt_remaining(new_rem),
        'expired': new_rem <= 0,
        'days_note': days_note,
        'merge_days': merge_days,
        'traffic_limit_bytes': new_limit_bytes,
        'traffic_limit_gb': _bytes_to_gb(new_limit_bytes) if new_limit_bytes is not None else None,
        'traffic_limit_label': _traffic_label(new_limit_bytes),
        'traffic_note': traffic_note,
        'limit_ip': int(limit_src.get('limit_ip') or 0),
        'limit_ip_label': _limit_ip_label(limit_src.get('limit_ip')),
        'registration_type': regtype_src.get('registration_type') or 'telegram',
        'registration_type_label': _regtype_label(regtype_src.get('registration_type')),
        'created_at': _iso(created) if created else None,
        'partner_balance_rub': partner_sum,
        'partner_ref_code': partner_code,
        'partner_percent_rub': keep_src.get('partner_percent_rub')
            if keep_src.get('partner_percent_rub') is not None
            else drop_src.get('partner_percent_rub'),
        'payments_count': int(left.get('payments_count') or 0) + int(right.get('payments_count') or 0),
        'payments_succeeded_sum': round(
            float(left.get('payments_succeeded_sum') or 0) + float(right.get('payments_succeeded_sum') or 0),
            2,
        ),
        'promo_codes': promo,
        'promo_count': len(promo),
        'invitees_count': invitees_total,
        'invited_by': invited_by,
        'invited_by_method': invited_by_method,
        'panel_tag': _panel_tag_for_merge(left, right),
        'is_blocked': int(keep_src.get('is_blocked') or 0),
        'is_trial_used': 1 if (left.get('is_trial_used') or right.get('is_trial_used')) else 0,
        'free_renewal_used': 1 if (left.get('free_renewal_used') or right.get('free_renewal_used')) else 0,
        'squads': uuid_src.get('squads') or [],
        'squads_label': uuid_src.get('squads_label') or 'не назначен',
        'renewal_squad': uuid_src.get('renewal_squad') or left.get('renewal_squad') or right.get('renewal_squad'),
        'warnings': warnings,
        'inherits': {
            'payments': True,
            'invitees': True,
            'promo_codes': True,
            'partner_balance_sum': True,
            'created_at_min': True,
        },
    }
    return {
        'left': {k: v for k, v in left.items() if not str(k).startswith('_')},
        'right': {k: v for k, v in right.items() if not str(k).startswith('_')},
        'result': result,
        'choices': {
            'keep_telegram_id_from': keep_tg_side,
            'keep_uuid_from': uuid_side,
            'keep_rw_username_from': username_side,
            'keep_email_from': email_side,
            'keep_limit_ip_from': limit_side,
            'keep_regtype_from': regtype_side,
            'days_from': days_side,
            'merge_days': merge_days,
            'traffic_mode': traffic_mode,
            'traffic_custom_gb': custom_gb,
        },
    }


async def _try_sql(db, sql: str, args: tuple = ()) -> None:
    try:
        await db.execute(sql, args)
    except Exception as e:
        logger.warning(f'[MERGE] SQL skip ({sql.split()[0:6]}): {e}')


async def _reassign_simple(db, table: str, column: str, src: int, dst: int) -> None:
    await _try_sql(db, f'UPDATE {table} SET {column} = ? WHERE {column} = ?', (dst, src))


async def _apply_local_merge(
    *,
    keep_tg: int,
    drop_tg: int,
    keep_raw: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    from web_admin.async_db import get_db_connection, get_table_columns_cached

    cols = set(await get_table_columns_cached('users') or [])
    async with get_db_connection() as db:
        try:
            await _try_sql(
                db,
                'UPDATE users SET email = NULL, xui_client_uuid = NULL, remnawave_user_id = NULL, '
                'remnawave_short_uuid = NULL, remnawave_username = NULL, partner_ref_code = NULL '
                'WHERE telegram_id = ?',
                (drop_tg,),
            )

            await _reassign_simple(db, 'payments', 'telegram_id', drop_tg, keep_tg)
            await _try_sql(
                db,
                'UPDATE promo_codes SET activated_by_telegram_id = ? WHERE activated_by_telegram_id = ?',
                (keep_tg, drop_tg),
            )
            await _try_sql(
                db,
                'INSERT OR IGNORE INTO promo_redemptions (code, telegram_id, used_at) '
                'SELECT code, ?, used_at FROM promo_redemptions WHERE telegram_id = ?',
                (keep_tg, drop_tg),
            )
            await _try_sql(db, 'DELETE FROM promo_redemptions WHERE telegram_id = ?', (drop_tg,))
            try:
                from web_admin.core.user_text_keys import merge_user_text_keys
                await merge_user_text_keys(db, keep_tg, drop_tg)
            except Exception as e:
                logger.warning(f'[MERGE] текстовые ключи: {e}')
            await _reassign_simple(db, 'device_limit_changes', 'telegram_id', drop_tg, keep_tg)
            await _reassign_simple(db, 'client_recreation_errors', 'telegram_id', drop_tg, keep_tg)
            await _try_sql(
                db,
                'INSERT OR IGNORE INTO user_enabled_servers (telegram_id, server_id) '
                'SELECT ?, server_id FROM user_enabled_servers WHERE telegram_id = ?',
                (keep_tg, drop_tg),
            )
            await _try_sql(db, 'DELETE FROM user_enabled_servers WHERE telegram_id = ?', (drop_tg,))
            await _try_sql(
                db,
                'UPDATE partner_accruals SET partner_id = ? WHERE partner_id = ?',
                (keep_tg, drop_tg),
            )
            await _try_sql(
                db,
                'UPDATE partner_accruals SET payer_id = ? WHERE payer_id = ?',
                (keep_tg, drop_tg),
            )
            await _try_sql(
                db,
                'UPDATE referral_payment_bonus SET ref_user_id = ? WHERE ref_user_id = ?',
                (keep_tg, drop_tg),
            )
            await _try_sql(
                db,
                'UPDATE referral_payment_bonus SET invited_user_id = ? WHERE invited_user_id = ?',
                (keep_tg, drop_tg),
            )
            try:
                async with db.execute(
                    'SELECT 1 FROM return_discounts WHERE telegram_id = ?', (keep_tg,)
                ) as cur:
                    keep_has_rd = await cur.fetchone()
                if keep_has_rd:
                    await db.execute('DELETE FROM return_discounts WHERE telegram_id = ?', (drop_tg,))
                else:
                    await db.execute(
                        'UPDATE return_discounts SET telegram_id = ? WHERE telegram_id = ?',
                        (keep_tg, drop_tg),
                    )
            except Exception as e:
                logger.warning(f'[MERGE] return_discounts: {e}')
            await _try_sql(
                db,
                'UPDATE REDACTED_CONFIG_VALUE_portal_tokens SET telegram_id = ?, client_uuid = ? '
                'WHERE telegram_id = ?',
                (keep_tg, result.get('uuid') or '', drop_tg),
            )
            await _try_sql(
                db,
                'UPDATE REDACTED_CONFIG_VALUE_portal_tokens SET client_uuid = ? WHERE telegram_id = ?',
                (result.get('uuid') or '', keep_tg),
            )
            await db.execute(
                'UPDATE users SET invited_by = ?, invited_by_method = COALESCE(invited_by_method, ?) '
                'WHERE invited_by = ? AND telegram_id NOT IN (?, ?)',
                (keep_tg, 'referral', drop_tg, keep_tg, drop_tg),
            )
            await db.execute(
                'UPDATE users SET invited_by = NULL, invited_by_method = NULL '
                'WHERE telegram_id = ? AND invited_by IN (?, ?)',
                (keep_tg, keep_tg, drop_tg),
            )

            end_iso = result.get('REDACTED_CONFIG_VALUE_end')
            created_iso = result.get('created_at') or utc_now_iso()
            assignments = {
                'email': result.get('email'),
                'xui_client_uuid': result.get('uuid'),
                'xui_client_email': result.get('xui_client_email') or result.get('email'),
                'remnawave_username': result.get('remnawave_username'),
                'remnawave_short_uuid': result.get('short_uuid'),
                'remnawave_user_id': result.get('remnawave_user_id'),
                'REDACTED_CONFIG_VALUE_end_date': end_iso,
                'limit_ip': int(result.get('limit_ip') or 0),
                'registration_type': result.get('registration_type') or 'telegram',
                'created_at': created_iso,
                'partner_balance_rub': float(result.get('partner_balance_rub') or 0),
                'partner_ref_code': result.get('partner_ref_code'),
                'partner_percent_rub': result.get('partner_percent_rub'),
                'invited_by': result.get('invited_by'),
                'invited_by_method': result.get('invited_by_method'),
                'is_trial_used': int(result.get('is_trial_used') or 0),
                'free_renewal_used': int(result.get('free_renewal_used') or 0),
                'is_blocked': int(result.get('is_blocked') or 0),
                'is_active': int(keep_raw.get('is_active') if keep_raw.get('is_active') is not None else 1),
                'show_partner_program_button': keep_raw.get('show_partner_program_button'),
                'user_tag': keep_raw.get('user_tag'),
                'pinned': int(keep_raw.get('pinned') or 0),
                'notified_expiring': 0,
                'notified_expired': 0,
            }
            set_parts = []
            values = []
            for col, val in assignments.items():
                if col in cols:
                    set_parts.append(f'{col} = ?')
                    values.append(val)
            if not set_parts:
                raise MergeError('Не удалось обновить итоговую запись пользователя')
            values.append(keep_tg)
            await db.execute(
                f"UPDATE users SET {', '.join(set_parts)} WHERE telegram_id = ?",
                tuple(values),
            )
            await db.execute('DELETE FROM users WHERE telegram_id = ?', (drop_tg,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def _apply_remnawave(
    *,
    keep_uuid: str,
    drop_uuid: str,
    short_uuid: Optional[str],
    squad_uuids: Optional[List[str]],
    keep_tg: int,
    new_end: Optional[datetime],
    traffic_limit_bytes: Optional[int],
    limit_ip: int,
    email: Optional[str],
    username: Optional[str] = None,
    panel_tag: Optional[str] = None,
) -> Dict[str, Any]:
    """Удаляет обоих клиентов панели и создаёт итогового с выбранным UUID и username."""
    from app_config import app_conf
    from remnawave_manager import remnawave_manager_instance

    info: Dict[str, Any] = {
        'drop_deleted': None,
        'keep_updated': None,
        'error': None,
    }
    try:
        await app_conf.load_settings()
        if not (
            app_conf.get('remnawave_enabled', False)
            and app_conf.get('remnawave_base_url')
            and app_conf.get('remnawave_api_token')
        ):
            info['error'] = 'Remnawave не настроен — панель не менялась'
            return info
        await remnawave_manager_instance._ensure_initialized()

        to_delete: List[str] = []
        for raw in (keep_uuid, drop_uuid):
            uid = (raw or '').strip()
            if uid and uid not in to_delete:
                to_delete.append(uid)
        deleted_n = 0
        for uid in to_delete:
            try:
                if await remnawave_manager_instance.delete_user(uid):
                    deleted_n += 1
            except Exception as e:
                logger.warning(f'[MERGE] Ошибка удаления Remnawave UUID {uid}: {e}')
        info['drop_deleted'] = deleted_n == len(to_delete) if to_delete else None

        if not keep_uuid:
            info['error'] = 'Нет UUID для итогового клиента'
            return info

        rw_name = (username or '').strip() or f'tg{int(keep_tg)}'
        expire_at = new_end
        now = datetime.now(timezone.utc)
        if expire_at is not None:
            if expire_at.tzinfo is None:
                expire_at = expire_at.replace(tzinfo=timezone.utc)
            else:
                expire_at = expire_at.astimezone(timezone.utc)
        if expire_at is None or expire_at <= now:
            expire_at = now + timedelta(seconds=5)

        squads = ','.join(s for s in (squad_uuids or []) if s)
        created = await remnawave_manager_instance.create_user(
            telegram_id=int(keep_tg),
            username=rw_name,
            days_valid=0,
            exact_expire_at=expire_at,
            traffic_limit_bytes_exact=traffic_limit_bytes,
            internal_squad_uuid=squads or None,
            short_uuid=(short_uuid or '').strip() or None,
            user_uuid=keep_uuid,
            hwid_device_limit=int(limit_ip or 0),
            tag=(panel_tag or '').strip() or None,
            email=(email or '').strip() or None,
            description=f'Telegram ID: {int(keep_tg)}',
        )
        if not created:
            info['keep_updated'] = False
            info['error'] = 'Не удалось создать итогового клиента в Remnawave'
            return info

        info['keep_updated'] = True
        info['uuid'] = keep_uuid
        info['short_uuid'] = created.get('short_uuid') or short_uuid
        info['remnawave_user_id'] = created.get('remnawave_user_id') or created.get('id')
        info['username'] = created.get('username') or rw_name
        logger.info(
            f'[MERGE] Remnawave пересоздан uuid={keep_uuid} id={info["remnawave_user_id"]} '
            f'user={info["username"]} tg={keep_tg}'
        )
    except Exception as e:
        info['keep_updated'] = False
        info['error'] = str(e)
        logger.exception(f'[MERGE] Remnawave apply failed: {e}')
    return info


async def execute_merge(id1: int, id2: int, choices: Dict[str, Any]) -> Dict[str, Any]:
    if id1 == id2:
        raise MergeError('Нужны два разных клиента')

    async with _merge_lock:
        left = await load_merge_source(id1)
        right = await load_merge_source(id2)
        if int(left['telegram_id']) == int(right['telegram_id']):
            raise MergeError('Это один и тот же клиент')

        preview = compute_merge_preview(left, right, choices)
        result = preview['result']
        if preview['choices']['traffic_mode'] == 'custom' and result.get('traffic_limit_bytes') is None:
            raise MergeError('Укажите число ГБ для начисления трафика')
        keep_tg = int(result['telegram_id'])
        drop_tg = int(result['drop_telegram_id'])
        keep_src = left if keep_tg == int(left['telegram_id']) else right

        keep_uuid = (result.get('uuid') or '').strip()
        leftover_uuids = []
        for card in (left, right):
            u = (card.get('uuid') or '').strip()
            if u and u != keep_uuid and u not in leftover_uuids:
                leftover_uuids.append(u)
        drop_uuid = leftover_uuids[0] if leftover_uuids else ''

        squad_uuids = [
            str(s.get('uuid') or '').strip()
            for s in (result.get('squads') or [])
            if str(s.get('uuid') or '').strip()
        ]
        remna_info = await _apply_remnawave(
            keep_uuid=keep_uuid,
            drop_uuid=drop_uuid,
            short_uuid=result.get('short_uuid'),
            squad_uuids=squad_uuids,
            keep_tg=keep_tg,
            new_end=_parse_dt(result.get('REDACTED_CONFIG_VALUE_end')),
            traffic_limit_bytes=result.get('traffic_limit_bytes'),
            limit_ip=int(result.get('limit_ip') or 0),
            email=result.get('email'),
            username=result.get('remnawave_username'),
            panel_tag=result.get('panel_tag'),
        )
        result['uuid'] = keep_uuid or result.get('uuid')
        if remna_info.get('short_uuid'):
            result['short_uuid'] = remna_info['short_uuid']
        if remna_info.get('remnawave_user_id') is not None:
            result['remnawave_user_id'] = remna_info['remnawave_user_id']
        if remna_info.get('username'):
            result['remnawave_username'] = remna_info['username']

        await _apply_local_merge(
            keep_tg=keep_tg,
            drop_tg=drop_tg,
            keep_raw=keep_src.get('_raw') or {},
            result=result,
        )

        if leftover_uuids:
            for u in leftover_uuids:
                await purge_devices_by_client_uuid(u, telegram_id=drop_tg)

        logger.info(
            f'[MERGE] {left["telegram_id"]} + {right["telegram_id"]} → {keep_tg} '
            f'(drop={drop_tg}, uuid={keep_uuid or "—"})'
        )
        return {
            'ok': True,
            'keep_telegram_id': keep_tg,
            'drop_telegram_id': drop_tg,
            'result': {k: v for k, v in result.items()},
            'before': {
                'a': _snapshot_for_log(left),
                'b': _snapshot_for_log(right),
            },
            'remnawave': remna_info,
            'choices': preview['choices'],
        }
