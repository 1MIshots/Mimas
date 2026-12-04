"""Telegram Free: кто допускается на отдельную ноду. Общее для админки (синхронизация) и xuiweb (ссылка).

На ноду попадают только клиенты с истёкшей подпиской: окончание в прошлом, но не раньше чем
`tgfree_days` суток назад, клиент не заблокирован и не выбрал лимит трафика ноды.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))

SETTING_ENABLED = 'tgfree_enabled'
SETTING_DAYS = 'tgfree_days'
SETTING_TRAFFIC_GB = 'tgfree_traffic_gb'
SETTING_LINKS = 'tgfree_links'

DEFAULT_DAYS = 3
DEFAULT_TRAFFIC_GB = 5.0
GB = 1024 ** 3


def parse_end(value) -> datetime | None:
    """REDACTED_CONFIG_VALUE_end_date → aware datetime. Строка без пояса — МСК, как в xuiweb и админке."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace(' ', 'T', 1))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=MSK)


def parse_days(raw) -> int:
    try:
        return max(1, min(365, int(float(raw))))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def parse_traffic_bytes(raw) -> int:
    """Лимит из настроек (ГБ, дробные можно) → байты. 0 — без лимита."""
    try:
        gb = float(str(raw).replace(',', '.'))
    except (TypeError, ValueError):
        gb = DEFAULT_TRAFFIC_GB
    return max(0, int(gb * GB))


def in_expired_window(end: datetime | None, days: int, now: datetime | None = None) -> bool:
    """Подписка уже истекла, но прошло меньше `days` суток."""
    if end is None:
        return False
    now = now or datetime.now(timezone.utc)
    return end <= now < end + timedelta(days=days)


def effective_limit(user_limit, global_limit: int) -> int:
    """Лимит клиента: свой из users, а если не задан — общий."""
    try:
        if user_limit is not None and str(user_limit) != '':
            return max(0, int(user_limit))
    except (TypeError, ValueError):
        pass
    return global_limit


def has_traffic_left(used, limit: int) -> bool:
    return limit <= 0 or int(used or 0) < limit


def same_period(stored_period, end_value) -> bool:
    """Счётчик относится к этому окончанию подписки. После продления дата другая — счётчик обнуляется."""
    return str(stored_period or '').strip() == str(end_value or '').strip()


def format_bytes(n) -> str:
    n = max(0, int(n or 0))
    if n < GB:
        return f'{round(n / 1024 ** 2)} МБ'
    gb = n / GB
    return (f'{gb:.0f}' if gb >= 100 or gb == int(gb) else f'{gb:.1f}'.replace('.', ',')) + ' ГБ'


def usage_label(used, limit: int) -> str:
    """«102 МБ / 500 МБ» — для названия ключа в подписке и модалки клиента."""
    return f'{format_bytes(used)} / {format_bytes(limit) if limit > 0 else "∞"}'


def with_remark_suffix(uri: str, suffix: str) -> str:
    """Дописать к названию ссылки (#фрагмент) « · suffix»."""
    from urllib.parse import quote, unquote

    base, sep, frag = uri.partition('#')
    name = unquote(frag) if sep else ''
    name = f'{name} · {suffix}' if name else suffix
    return f'{base}#{quote(name, safe="")}'
