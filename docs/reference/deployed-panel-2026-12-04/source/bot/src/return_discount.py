"""Скидка возвращения: один раз на клиента, только на продление подписки.

Правила:
- Клиент уже оплачивал подписку (не триал / GB / лимит устройств).
- Подписка истекла и прошло N суток (настройка).
- Скидка на все тарифы продления, процент фиксируется в оффере.
- Один оффер на telegram_id за жизнь.
- Срабатывает на один вызов создания платежа (consume атомарно).
- Не действует на первую покупку, GB, расширение лимита, CloudTips.
- Telegram-уведомления только клиентам бота (не registration_type=site).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from loguru import logger

import db_helpers
from app_config import app_conf

SITE_TELEGRAM_ID_MIN = 10_000_000_000

STATUS_OFFERED = "offered"
STATUS_CONSUMED = "consumed"
STATUS_CLOSED = "closed"

DEFAULT_TEXT = (
    "🎁 <b>Специальное предложение</b>\n\n"
    "Ваша подписка истекла, но мы будем рады вас видеть снова.\n\n"
    "Скидка <b>{percent}%</b> на продление — действует на один платёж."
)


@dataclass(frozen=True)
class QuotedPrice:
    amount: float
    original: float
    percent: int
    applied: bool

    def meta_extra(self) -> dict:
        if not self.applied:
            return {}
        return {
            "return_discount_percent": self.percent,
            "return_discount_original_price": self.original,
        }


def _setting_bool(key: str, default: bool = False) -> bool:
    v = app_conf.get(key, "1" if default else "0")
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _setting_int(key: str, default: int) -> int:
    try:
        v = app_conf.get(key, default)
        if v is None or str(v).strip() == "":
            return default
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


def is_enabled() -> bool:
    return _setting_bool("return_discount_enabled", False)


def get_percent() -> int:
    p = _setting_int("return_discount_percent", 20)
    return max(1, min(90, p))


def get_delay_days() -> int:
    return max(1, _setting_int("return_discount_delay_days", 3))


def get_notify_max() -> int:
    return max(1, min(10, _setting_int("return_discount_notify_max", 3)))


def get_notify_interval() -> timedelta:
    hours = max(1, _setting_int("return_discount_notify_interval_hours", 24))
    return timedelta(hours=hours)


def is_site_registration(user: Optional[dict], telegram_id: int | None = None) -> bool:
    """Клиенты сайта: нет Telegram-чата, уведомления бота им не отправляем."""
    if user:
        reg = str(user.get("registration_type") or "telegram").strip().lower()
        if reg == "site":
            return True
        try:
            tid = int(user.get("telegram_id") or telegram_id or 0)
        except (TypeError, ValueError):
            tid = 0
    else:
        try:
            tid = int(telegram_id or 0)
        except (TypeError, ValueError):
            tid = 0
    return tid >= SITE_TELEGRAM_ID_MIN


def format_price(amount: float) -> str:
    try:
        p = float(amount)
    except (TypeError, ValueError):
        return str(amount)
    if p.is_integer():
        return str(int(p))
    s = f"{p:.2f}".rstrip("0").rstrip(".")
    return s


def apply_percent(amount: float, percent: int) -> float:
    try:
        orig = float(amount)
    except (TypeError, ValueError):
        return 0.0
    p = int(percent or 0)
    if p <= 0:
        return orig
    new = round(orig * (100 - p) / 100.0 + 1e-12, 2)
    if new <= 0:
        new = 0.01
    if new > orig:
        return orig
    return new


def _parse_dt(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row_to_offer(row) -> dict:
    keys = (
        "telegram_id", "percent", "status", "notify_count",
        "last_notify_at", "offered_at", "consumed_at",
        "consumed_payment_id", "expiry_anchor",
    )
    if hasattr(row, "keys"):
        return {k: row[k] for k in keys if k in row.keys()}
    return {
        "telegram_id": row[0],
        "percent": row[1],
        "status": row[2],
        "notify_count": row[3],
        "last_notify_at": row[4],
        "offered_at": row[5],
        "consumed_at": row[6],
        "consumed_payment_id": row[7],
        "expiry_anchor": row[8],
    }


async def get_offer(telegram_id: int) -> Optional[dict]:
    async with db_helpers.get_db_connection_safe() as db:
        db.row_factory = __import__("aiosqlite").Row
        async with db.execute(
            "SELECT telegram_id, percent, status, notify_count, last_notify_at, "
            "offered_at, consumed_at, consumed_payment_id, expiry_anchor "
            "FROM return_discounts WHERE telegram_id = ?",
            (int(telegram_id),),
        ) as cur:
            row = await cur.fetchone()
            return _row_to_offer(row) if row else None


def _subscription_expired_for(user: dict, delay_days: int, now: datetime) -> tuple[bool, Optional[datetime]]:
    end = _parse_dt(user.get("REDACTED_CONFIG_VALUE_end_date"))
    if not end:
        return False, None
    if end >= now:
        return False, end
    return (now - end) >= timedelta(days=delay_days), end


async def _user_eligible_for_new_offer(telegram_id: int) -> tuple[bool, Optional[dict], Optional[str]]:
    if not is_enabled():
        return False, None, None
    percent = get_percent()
    user = await db_helpers.get_user(int(telegram_id))
    if not user:
        return False, None, None
    if int(user.get("is_active") or 0) != 1:
        return False, None, None
    if int(user.get("is_blocked") or 0) == 1:
        return False, None, None
    ok_expired, end = _subscription_expired_for(user, get_delay_days(), _now())
    if not ok_expired:
        return False, user, None
    if not await db_helpers.user_has_succeeded_subscription_payment(int(telegram_id)):
        return False, user, None
    anchor = end.isoformat() if end else None
    return True, user, anchor


async def get_or_create_offer(telegram_id: int) -> Optional[dict]:
    """Активный оффер (status=offered) либо создаёт его, если клиент подходит.

    Если оффер уже consumed/closed — скидки больше не будет (один раз за жизнь).
    Если подписка снова активна при offered — закрываем оффер.
    """
    tid = int(telegram_id)
    existing = await get_offer(tid)
    if existing:
        if existing.get("status") != STATUS_OFFERED:
            return None
        if not is_enabled():
            return None
        user = await db_helpers.get_user(tid)
        if not user:
            return None
        end = _parse_dt(user.get("REDACTED_CONFIG_VALUE_end_date"))
        now = _now()
        if end and end > now:
            await close_on_successful_return(tid)
            return None
        if int(user.get("is_blocked") or 0) == 1:
            return None
        return existing

    eligible, user, anchor = await _user_eligible_for_new_offer(tid)
    if not eligible:
        return None
    percent = get_percent()
    now_iso = db_helpers.utc_now_iso()
    try:
        async with db_helpers.get_db_connection_safe() as db:
            await db.execute(
                """
                INSERT INTO return_discounts (
                    telegram_id, percent, status, notify_count,
                    last_notify_at, offered_at, expiry_anchor
                ) VALUES (?, ?, ?, 0, NULL, ?, ?)
                """,
                (tid, percent, STATUS_OFFERED, now_iso, anchor),
            )
            await db.commit()
        logger.info(
            f"return_discount: оффер создан user={tid} percent={percent} "
            f"reg={user.get('registration_type') if user else ''}"
        )
    except Exception as e:
        # Гонка: второй INSERT на тот же PK.
        logger.debug(f"return_discount: insert user={tid}: {e}")
    created = await get_offer(tid)
    if created and created.get("status") == STATUS_OFFERED:
        return created
    return None


async def quote_display(telegram_id: int, original: float) -> QuotedPrice:
    """Цена для показа. Оффер не сжигает."""
    try:
        orig = float(original)
    except (TypeError, ValueError):
        orig = 0.0
    if orig <= 0 or not is_enabled():
        return QuotedPrice(orig, orig, 0, False)
    offer = await get_or_create_offer(int(telegram_id))
    if not offer or offer.get("status") != STATUS_OFFERED:
        return QuotedPrice(orig, orig, 0, False)
    percent = int(offer.get("percent") or 0)
    if percent <= 0:
        return QuotedPrice(orig, orig, 0, False)
    return QuotedPrice(apply_percent(orig, percent), orig, percent, True)


async def consume_for_payment(
    telegram_id: int,
    original: float,
    payment_id: str,
) -> QuotedPrice:
    """Атомарно сжигает оффер на этот вызов платежа. Иначе полная цена."""
    try:
        orig = float(original)
    except (TypeError, ValueError):
        orig = 0.0
    if orig <= 0 or not is_enabled() or not payment_id:
        return QuotedPrice(orig, orig, 0, False)

    offer = await get_or_create_offer(int(telegram_id))
    if not offer or offer.get("status") != STATUS_OFFERED:
        return QuotedPrice(orig, orig, 0, False)
    percent = int(offer.get("percent") or 0)
    if percent <= 0:
        return QuotedPrice(orig, orig, 0, False)

    now_iso = db_helpers.utc_now_iso()
    async with db_helpers.get_db_connection_safe() as db:
        cur = await db.execute(
            """
            UPDATE return_discounts
               SET status = ?, consumed_at = ?, consumed_payment_id = ?
             WHERE telegram_id = ? AND status = ?
            """,
            (STATUS_CONSUMED, now_iso, str(payment_id), int(telegram_id), STATUS_OFFERED),
        )
        await db.commit()
        if cur.rowcount != 1:
            logger.info(
                f"return_discount: consume промах user={telegram_id} "
                f"payment={payment_id} (уже использована или закрыта)"
            )
            return QuotedPrice(orig, orig, 0, False)

    amount = apply_percent(orig, percent)
    logger.info(
        f"return_discount: consumed user={telegram_id} percent={percent} "
        f"{orig} → {amount} payment={payment_id}"
    )
    return QuotedPrice(amount, orig, percent, True)


async def close_on_successful_return(telegram_id: int) -> None:
    """Клиент вернулся без скидки (продлил/промокод) — слот на жизнь закрыт."""
    try:
        async with db_helpers.get_db_connection_safe() as db:
            cur = await db.execute(
                """
                UPDATE return_discounts
                   SET status = ?
                 WHERE telegram_id = ? AND status = ?
                """,
                (STATUS_CLOSED, int(telegram_id), STATUS_OFFERED),
            )
            await db.commit()
            if cur.rowcount:
                logger.info(f"return_discount: closed user={telegram_id} (вернулся без скидки)")
    except Exception as e:
        logger.warning(f"return_discount: close user={telegram_id}: {e}")


async def mark_notified(telegram_id: int) -> int:
    """+1 к счётчику уведомлений. Возвращает новый notify_count или -1."""
    now_iso = db_helpers.utc_now_iso()
    async with db_helpers.get_db_connection_safe() as db:
        await db.execute(
            """
            UPDATE return_discounts
               SET notify_count = notify_count + 1, last_notify_at = ?
             WHERE telegram_id = ? AND status = ?
            """,
            (now_iso, int(telegram_id), STATUS_OFFERED),
        )
        await db.commit()
        async with db.execute(
            "SELECT notify_count FROM return_discounts WHERE telegram_id = ?",
            (int(telegram_id),),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else -1


async def iter_users_needing_offer() -> list[int]:
    """Кандидаты без строки в return_discounts (точную проверку делает get_or_create)."""
    if not is_enabled():
        return []
    delay = get_delay_days()
    now = _now()
    async with db_helpers.get_db_connection_safe() as db:
        async with db.execute(
            """
            SELECT u.telegram_id, u.REDACTED_CONFIG_VALUE_end_date
              FROM users u
              LEFT JOIN return_discounts rd ON rd.telegram_id = u.telegram_id
             WHERE rd.telegram_id IS NULL
               AND u.is_active = 1
               AND COALESCE(u.is_blocked, 0) = 0
               AND u.REDACTED_CONFIG_VALUE_end_date IS NOT NULL
            """,
        ) as cur:
            rows = await cur.fetchall()
    out = []
    for tid, end_str in rows:
        end = _parse_dt(end_str)
        if not end or end >= now:
            continue
        if (now - end) < timedelta(days=delay):
            continue
        out.append(int(tid))
    return out


async def iter_offers_to_notify() -> list[dict]:
    """Offered-офферы, которым ещё можно слать Telegram (без site)."""
    if not is_enabled():
        return []
    max_n = get_notify_max()
    async with db_helpers.get_db_connection_safe() as db:
        db.row_factory = __import__("aiosqlite").Row
        async with db.execute(
            """
            SELECT rd.telegram_id, rd.percent, rd.status, rd.notify_count,
                   rd.last_notify_at, rd.offered_at, rd.consumed_at,
                   rd.consumed_payment_id, rd.expiry_anchor,
                   u.registration_type, u.REDACTED_CONFIG_VALUE_end_date,
                   u.is_blocked, u.is_active
              FROM return_discounts rd
              JOIN users u ON u.telegram_id = rd.telegram_id
             WHERE rd.status = ?
               AND rd.notify_count < ?
               AND u.is_active = 1
               AND COALESCE(u.is_blocked, 0) = 0
            """,
            (STATUS_OFFERED, max_n),
        ) as cur:
            rows = await cur.fetchall()

    interval = get_notify_interval()
    now = _now()
    out: list[dict] = []
    for row in rows:
        offer = _row_to_offer(row)
        user = {
            "telegram_id": offer["telegram_id"],
            "registration_type": row["registration_type"],
        }
        if is_site_registration(user, offer["telegram_id"]):
            continue
        end = _parse_dt(row["REDACTED_CONFIG_VALUE_end_date"])
        if end and end > now:
            await close_on_successful_return(int(offer["telegram_id"]))
            continue
        last = _parse_dt(offer.get("last_notify_at"))
        if last and (now - last) < interval:
            continue
        out.append(offer)
    return out


def notification_text(percent: int) -> str:
    tpl = app_conf.get("text_return_discount", DEFAULT_TEXT) or DEFAULT_TEXT
    try:
        return tpl.format(percent=int(percent))
    except Exception:
        return DEFAULT_TEXT.format(percent=int(percent))


async def apply_to_tariff_dicts(telegram_id: int, tariffs: list[dict]) -> Optional[QuotedPrice]:
    """Пишет discounted price / original_price / discount_percent в копии тарифов."""
    if not tariffs:
        return None
    sample = 0.0
    try:
        sample = float(tariffs[0].get("price") or 0)
    except (TypeError, ValueError):
        sample = 0.0
    quoted = await quote_display(int(telegram_id), sample if sample > 0 else 1.0)
    if not quoted.applied:
        return quoted
    for t in tariffs:
        try:
            orig = float(t.get("price") or 0)
        except (TypeError, ValueError):
            continue
        t["original_price"] = orig
        t["price"] = apply_percent(orig, quoted.percent)
        t["discount_percent"] = quoted.percent
    return quoted
