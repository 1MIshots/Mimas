"""Абуз триала по HWID: несколько аккаунтов без оплат на одном устройстве.

Проверка на лету в xuiweb при GET /api/sub/{uuid}. В hwid_blocklist ничего
не пишется.

trial_days+1 — только текущий запрос: старых при обновлении подписки не трогаем.
На HWID смотрим всех живых. Есть хотя бы одна succeeded-оплата (даже год назад)
→ ключи. Оплат нет и живых аккаунтов ≥ порога → заглушка этому новому запросу.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Sequence

SETTING_ENABLED = 'trial_hwid_abuse_enabled'
SETTING_THRESHOLD = 'trial_hwid_abuse_threshold'
SETTING_TRIAL_DAYS = 'trial_days'

DEFAULT_THRESHOLD = 3
MIN_THRESHOLD = 2
MAX_THRESHOLD = 50
DEFAULT_TRIAL_DAYS = 3
_IN_CHUNK = 400

GetBotDbFn = Callable[[], Awaitable[Any]]

_log = logging.getLogger('xuiweb.abuse.trial_hwid')


def parse_enabled(raw: Any) -> bool:
    return str(raw or '').strip().lower() in ('1', 'true', 'yes', 'on')


def parse_threshold(raw: Any, default: int = DEFAULT_THRESHOLD) -> int:
    try:
        return max(MIN_THRESHOLD, min(int(float(raw)), MAX_THRESHOLD))
    except (TypeError, ValueError):
        return default


def parse_trial_days(raw: Any, default: int = DEFAULT_TRIAL_DAYS) -> int:
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return default


def window_days(trial_days: int) -> int:
    return max(1, int(trial_days) + 1)


def normalize_hwid(hwid: str | None) -> str:
    h = (hwid or '').strip()
    if not h or h in ('-', '—'):
        return ''
    return h


def _parse_created_at(raw: Any) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_within_trial_window(created_at_raw: Any, *, trial_days: int, now: datetime | None = None) -> bool:
    created = _parse_created_at(created_at_raw)
    if created is None:
        return False
    now = now or datetime.now(timezone.utc)
    return created >= now - timedelta(days=window_days(trial_days))


def _as_telegram_id(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _chunks(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


async def load_trial_hwid_abuse_cfg(get_bot_db: GetBotDbFn) -> dict[str, Any]:
    """Читает enabled / порог / trial_days одним запросом. Fail-open: выключено."""
    defaults = {
        'enabled': False,
        'threshold': DEFAULT_THRESHOLD,
        'trial_days': DEFAULT_TRIAL_DAYS,
        'window_days': window_days(DEFAULT_TRIAL_DAYS),
    }
    conn = await get_bot_db()
    if not conn:
        return defaults
    try:
        keys = (SETTING_ENABLED, SETTING_THRESHOLD, SETTING_TRIAL_DAYS)
        placeholders = ','.join('?' * len(keys))
        async with conn.cursor() as cur:
            await cur.execute(
                f'SELECT key, value FROM settings WHERE key IN ({placeholders})',
                keys,
            )
            rows = await cur.fetchall()
        by_key = {str(k): v for k, v in rows} if rows else {}
        trial_days = parse_trial_days(by_key.get(SETTING_TRIAL_DAYS), DEFAULT_TRIAL_DAYS)
        return {
            'enabled': parse_enabled(by_key.get(SETTING_ENABLED, '0')),
            'threshold': parse_threshold(by_key.get(SETTING_THRESHOLD), DEFAULT_THRESHOLD),
            'trial_days': trial_days,
            'window_days': window_days(trial_days),
        }
    except Exception as e:
        _log.warning('failed to load trial hwid abuse settings: %s', e)
        return defaults
    finally:
        await conn.close()


async def _uuids_for_hwid(hwid: str) -> list[str]:
    """UUID из devices.db с этим HWID (без учёта регистра). Текущий uuid добавляет вызывающий."""
    try:
        from devices.database import get_db_connection
    except ImportError:
        return []

    needle = hwid.strip().lower()
    async with get_db_connection(read_only=True) as db:
        cursor = await db.execute(
            """
            SELECT DISTINCT uuid
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid IS NOT NULL AND TRIM(uuid) != ''
              AND hwid IS NOT NULL AND TRIM(hwid) != '' AND TRIM(hwid) != '-'
              AND LOWER(TRIM(hwid)) = ?
            """,
            (needle,),
        )
        rows = await cursor.fetchall()
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        uuid = str(row[0] or '').strip()
        key = uuid.lower()
        if not uuid or key in seen:
            continue
        seen.add(key)
        out.append(uuid)
    return out


def _norm_uuid_set(uuids: Sequence[str]) -> list[str]:
    norms: list[str] = []
    seen: set[str] = set()
    for raw in uuids:
        key = str(raw or '').strip().lower()
        if key and key not in seen:
            seen.add(key)
            norms.append(key)
    return norms


async def _users_for_uuids(
    uuids: Sequence[str],
    get_bot_db: GetBotDbFn,
) -> list[dict[str, Any]]:
    """Только живые клиенты из users. UUID из лога без строки в users — не возвращаем."""
    norms = _norm_uuid_set(uuids)
    if not norms:
        return []

    conn = await get_bot_db()
    if not conn:
        return []
    users: list[dict[str, Any]] = []
    try:
        async with conn.cursor() as cur:
            for chunk in _chunks(norms, _IN_CHUNK):
                ph = ','.join('?' * len(chunk))
                await cur.execute(
                    f"""
                    SELECT telegram_id, created_at, REDACTED_CONFIG_VALUE_end_date,
                           xui_client_uuid, remnawave_short_uuid,
                           COALESCE(is_blocked, 0), COALESCE(is_trial_used, 0),
                           username,
                           EXISTS (
                               SELECT 1 FROM payments p
                               WHERE TRIM(CAST(p.telegram_id AS TEXT))
                                   = TRIM(CAST(users.telegram_id AS TEXT))
                                 AND LOWER(TRIM(COALESCE(p.status, ''))) = 'succeeded'
                           ) AS has_payment
                    FROM users
                    WHERE (
                        xui_client_uuid IS NOT NULL AND TRIM(xui_client_uuid) != ''
                        AND LOWER(TRIM(xui_client_uuid)) IN ({ph})
                    ) OR (
                        remnawave_short_uuid IS NOT NULL AND TRIM(remnawave_short_uuid) != ''
                        AND LOWER(TRIM(remnawave_short_uuid)) IN ({ph})
                    )
                    """,
                    tuple(chunk) + tuple(chunk),
                )
                rows = await cur.fetchall()
                for row in rows:
                    telegram_id = _as_telegram_id(row[0])
                    if telegram_id == 0:
                        continue
                    users.append({
                        'telegram_id': telegram_id,
                        'created_at': row[1],
                        'REDACTED_CONFIG_VALUE_end_date': row[2],
                        'xui_client_uuid': row[3],
                        'remnawave_short_uuid': row[4],
                        'is_blocked': bool(int(row[5] or 0)),
                        'is_trial_used': bool(int(row[6] or 0)),
                        'username': str(row[7] or '').strip(),
                        'has_payment': bool(int(row[8] or 0)),
                    })
        return users
    finally:
        await conn.close()


async def _paid_telegram_ids(
    telegram_ids: Sequence[int],
    get_bot_db: GetBotDbFn,
) -> set[int]:
    ids = sorted({_as_telegram_id(t) for t in telegram_ids})
    ids = [tid for tid in ids if tid != 0]
    if not ids:
        return set()
    conn = await get_bot_db()
    if not conn:
        return set()
    paid: set[int] = set()
    try:
        async with conn.cursor() as cur:
            for chunk in _chunks(ids, _IN_CHUNK):
                ph = ','.join('?' * len(chunk))
                str_ids = [str(tid) for tid in chunk]
                await cur.execute(
                    f"""
                    SELECT DISTINCT telegram_id
                    FROM payments
                    WHERE LOWER(TRIM(COALESCE(status, ''))) = 'succeeded'
                      AND TRIM(CAST(telegram_id AS TEXT)) IN ({ph})
                    """,
                    tuple(str_ids),
                )
                rows = await cur.fetchall()
                for row in rows:
                    tid = _as_telegram_id(row[0])
                    if tid:
                        paid.add(tid)
        return paid
    finally:
        await conn.close()


async def should_block_trial_hwid_abuse(
    *,
    uuid: str,
    hwid: str,
    sub_details: dict[str, Any],
    get_bot_db: GetBotDbFn,
    cfg: dict[str, Any] | None = None,
) -> bool:
    """True — этому запросу отдать заглушку HWID_BLOCKED вместо ключей.

    Fail-open: ошибка БД / выключено / нет HWID / вне окна регистрации /
    на HWID уже есть succeeded-оплата → False.
    Текущий uuid всегда входит в множество, даже если запись в devices.db
    ещё в write-очереди.
    """
    if cfg is None:
        cfg = await load_trial_hwid_abuse_cfg(get_bot_db)
    if not cfg.get('enabled'):
        return False

    hwid_norm = normalize_hwid(hwid)
    if not hwid_norm:
        return False

    current_uuid = (uuid or '').strip()
    if not current_uuid:
        return False

    current_tid = _as_telegram_id(sub_details.get('telegram_id'))
    if current_tid == 0:
        return False

    trial_days = parse_trial_days(cfg.get('trial_days'), DEFAULT_TRIAL_DAYS)
    if not is_within_trial_window(sub_details.get('created_at'), trial_days=trial_days):
        return False

    threshold = parse_threshold(cfg.get('threshold'), DEFAULT_THRESHOLD)

    try:
        paid_self = await _paid_telegram_ids([current_tid], get_bot_db)
        if current_tid in paid_self:
            return False

        db_uuids = await _uuids_for_hwid(hwid_norm)
        users = await _users_for_uuids([*db_uuids, current_uuid], get_bot_db)

        by_tid: dict[int, dict[str, Any]] = {}
        for user in users:
            tid = _as_telegram_id(user.get('telegram_id'))
            if tid == 0:
                continue
            by_tid.setdefault(tid, user)
        prev = by_tid.get(current_tid) or {}
        by_tid[current_tid] = {
            **prev,
            'telegram_id': current_tid,
            'created_at': sub_details.get('created_at') or prev.get('created_at'),
            'REDACTED_CONFIG_VALUE_end_date': sub_details.get('end_date_iso') or prev.get('REDACTED_CONFIG_VALUE_end_date'),
            'is_blocked': bool(sub_details.get('is_blocked')),
            'username': str(sub_details.get('username') or prev.get('username') or '').strip(),
            'xui_client_uuid': current_uuid or prev.get('xui_client_uuid'),
            'has_payment': bool(prev.get('has_payment')) or (current_tid in paid_self),
        }

        paid_all = await _paid_telegram_ids(list(by_tid.keys()), get_bot_db)
        paid_on_hwid = False
        live_unpaid: set[int] = set()
        for tid, user in by_tid.items():
            if user.get('has_payment') or tid in paid_all:
                paid_on_hwid = True
                continue
            if user.get('is_blocked'):
                continue
            live_unpaid.add(tid)

        if paid_on_hwid:
            return False

        count = len(live_unpaid)
        if count < threshold:
            return False

        accounts = []
        for tid in sorted(live_unpaid):
            user = by_tid.get(tid) or {}
            uuid_val = str(user.get('xui_client_uuid') or user.get('remnawave_short_uuid') or '').strip()
            accounts.append({
                'telegram_id': tid,
                'username': str(user.get('username') or '').strip(),
                'uuid': uuid_val,
                'created_at': user.get('created_at') or '',
            })
        try:
            from .journal import record_trial_hwid_abuse_hit
        except ImportError:
            from abuse.journal import record_trial_hwid_abuse_hit  # type: ignore[no-redef]
        try:
            await record_trial_hwid_abuse_hit(
                hwid=hwid_norm,
                accounts=accounts,
                threshold=threshold,
                window_days=window_days(trial_days),
            )
        except Exception as e:
            _log.warning('trial hwid abuse journal failed for %s: %s', current_uuid, e)

        _log.info(
            '[trial-hwid-abuse] stub uuid=%s tg=%s hwid=%s… '
            'unpaid=%s unpaid_tids=%s live=%s log_uuids=%s threshold=%s',
            current_uuid,
            current_tid,
            hwid_norm[:16],
            count,
            sorted(live_unpaid),
            len(by_tid),
            len(db_uuids),
            threshold,
        )
        return True
    except Exception as e:
        _log.warning('trial hwid abuse check failed for %s: %s', current_uuid, e)
        return False
