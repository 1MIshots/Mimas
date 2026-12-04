"""Обогащение записей HWID клиентами из devices.db + users."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple


def normalize_hwid_scan_params(
    min_accounts: Any,
    tolerance: Any,
    *,
    default_min_accounts: int = 2,
    default_tolerance: float = 1.5,
) -> Tuple[int, float, float]:
    """min_accounts, tolerance, threshold для проверки HWID."""
    try:
        min_accounts = max(2, min(int(min_accounts), 50))
    except (TypeError, ValueError):
        min_accounts = default_min_accounts
    try:
        tolerance = max(1.0, min(float(tolerance), 10.0))
    except (TypeError, ValueError):
        tolerance = default_tolerance
    threshold = min_accounts * tolerance
    return min_accounts, tolerance, threshold


def is_hwid_violation(account_count: int, min_accounts: int, tolerance: float) -> bool:
    """
    Коэффициент 1 — строгий порог: >= min аккаунтов на HWID уже нарушение.
    Коэффициент > 1 — допуск: аккаунтов должно быть больше min × коэфф.
    """
    count = int(account_count or 0)
    if count <= 0:
        return False
    if tolerance <= 1.0:
        return count >= min_accounts
    return count > min_accounts * tolerance


def _is_user_sub_active(user_data: Optional[Dict[str, Any]]) -> bool:
    """Живая подписка: REDACTED_CONFIG_VALUE_end_date строго в будущем (UTC)."""
    if not user_data:
        return False
    from db_helpers import is_subscription_end_active
    return is_subscription_end_active(user_data.get('REDACTED_CONFIG_VALUE_end_date'))


def hwid_has_active_account(accounts: List[Dict[str, Any]]) -> bool:
    """Есть ли на HWID хотя бы одна живая подписка."""
    return any(a.get('sub_active') for a in accounts or [])


def enrich_hwid_clients(
    clients: List[Dict[str, Any]],
    users_by_uuid: Dict[str, Dict[str, Any]],
    paid_telegram_ids: Set[int],
    *,
    include_blocked: bool = False,
    include_orphans: bool = False,
    extra_user_fields: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Сопоставляет UUID из devices.db с users.

    include_orphans=False — uuid без записи в users (удалённые) не входят в подсчёт нарушений.
    include_blocked=False — клиенты с is_blocked не входят в подсчёт (если не включён чекбокс).
    Истёкшие остаются в списке (цепочка «истёк → новый аккаунт»). Отсечь HWID,
    где все истекли, нужно отдельно через hwid_has_active_account().
    """
    extra_user_fields = extra_user_fields or {}
    out: List[Dict[str, Any]] = []

    for client in clients or []:
        uuid = client.get('uuid')
        user_data = users_by_uuid.get(uuid) if uuid else None

        if not user_data:
            if not include_orphans:
                continue
            out.append({
                **client,
                'telegram_id': None,
                'username': '',
                'email': '',
                'is_trial': False,
                'has_payment': False,
                'is_blocked': False,
                'in_users': False,
                'sub_active': False,
            })
            continue

        is_blocked = bool(user_data.get('is_blocked', 0))
        if is_blocked and not include_blocked:
            continue

        sub_active = _is_user_sub_active(user_data)

        tid = user_data.get('telegram_id')
        has_payment = int(tid) in paid_telegram_ids if tid is not None else False
        entry: Dict[str, Any] = {
            **client,
            'telegram_id': tid,
            'username': user_data.get('username'),
            'email': user_data.get('xui_client_email'),
            'is_trial': bool(user_data.get('is_trial_used')),
            'has_payment': has_payment,
            'is_blocked': is_blocked,
            'in_users': True,
            'sub_active': sub_active,
        }
        for out_key, src_key in extra_user_fields.items():
            entry[out_key] = user_data.get(src_key)
        out.append(entry)

    return out
