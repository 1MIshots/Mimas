"""Теги пользователя в панели Remnawave: TRIAL у триала, PAID у тех, кто платил.

По тегу внешняя админка (и сама панель в списке пользователей) отличает
пробных от платящих. Без него человек, который взял триал, получил заглушку
и пошёл в кассу, выглядит для детекта абуза так же, как накрутчик.

Правило:
  * хотя бы одна успешная оплата — PAID;
  * триал у того, кто ни разу не платил, — TRIAL;
  * промокоды, бонусы и продления админом тег не трогают: иначе абузер с
    промокодом стал бы «платным».

Имена берутся из .env: TRIAL_USER_TAG и PAID_USER_TAG (по умолчанию TRIAL и
PAID). Пустое значение выключает свой тег. Формат — как у панели: до 16
символов, A–Z, 0–9 и подчёркивание.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Dict, Iterable, List, Optional, Set

from loguru import logger

DEFAULT_TRIAL_TAG = 'TRIAL'
DEFAULT_PAID_TAG = 'PAID'
TAG_RE = re.compile(r'^[A-Z0-9_]{1,16}$')
BACKFILL_SETTING = 'panel_tags_backfill_v1_done'

# Фоновые задачи держим ссылкой, иначе сборщик мусора может снять их до конца
_tasks: Set[asyncio.Task] = set()


def _tag_from_env(name: str, default: str) -> Optional[str]:
    """Тег из .env: нет переменной — по умолчанию, пустая — тег выключен."""
    if name in os.environ:
        raw = os.environ.get(name) or ''
    else:
        raw = default
    tag = raw.strip().upper()
    if not tag:
        return None
    if not TAG_RE.fullmatch(tag):
        logger.warning(f"[TAGS] {name}={raw!r}: нужен формат A–Z, 0–9, _ до 16 символов — тег выключен")
        return None
    return tag


def trial_tag() -> Optional[str]:
    return _tag_from_env('TRIAL_USER_TAG', DEFAULT_TRIAL_TAG)


def paid_tag() -> Optional[str]:
    return _tag_from_env('PAID_USER_TAG', DEFAULT_PAID_TAG)


async def has_succeeded_payment(telegram_id: int) -> bool:
    import db_helpers

    async with db_helpers.get_db_connection_safe() as db:
        async with db.execute(
            "SELECT 1 FROM payments WHERE telegram_id = ? AND status = 'succeeded' LIMIT 1",
            (int(telegram_id),),
        ) as cur:
            return await cur.fetchone() is not None


async def tag_for_grant(telegram_id: int, is_trial: bool) -> Optional[str]:
    """Тег при выдаче подписки. None — не менять тот, что уже стоит в панели."""
    try:
        if await has_succeeded_payment(telegram_id):
            return paid_tag()
    except Exception as e:
        logger.warning(f"[TAGS] проверка оплат {telegram_id}: {e}")
        return None
    return trial_tag() if is_trial else None


async def mark_paid(telegram_id: int) -> bool:
    """Поставить PAID после успешной оплаты. Ошибка панели не бросается наружу."""
    tag = paid_tag()
    if not tag:
        return False
    from remnawave_manager import remnawave_manager_instance

    try:
        return await remnawave_manager_instance.set_user_tag_for_telegram_id(int(telegram_id), tag)
    except Exception as e:
        logger.warning(f"[TAGS] PAID для {telegram_id}: {e}")
        return False


async def mark_paid_by_payment(payment_id: str) -> None:
    """Хук смены статуса платежа на succeeded: находит плательщика и ставит PAID."""
    import db_helpers

    try:
        async with db_helpers.get_db_connection_safe() as db:
            async with db.execute(
                "SELECT telegram_id FROM payments WHERE payment_id = ?", (payment_id,)
            ) as cur:
                row = await cur.fetchone()
    except Exception as e:
        logger.warning(f"[TAGS] платёж {payment_id}: {e}")
        return
    if row and row[0]:
        await mark_paid(int(row[0]))


def schedule_mark_paid(payment_id: str) -> None:
    """Запустить простановку PAID в фоне: смена статуса платежа не ждёт панель."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(mark_paid_by_payment(payment_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _chunks(items: List[int], size: int) -> Iterable[List[int]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


async def backfill() -> Dict[str, int]:
    """Разово проставить теги всем, кто уже есть: платил — PAID, брал триал — TRIAL.

    Отметка в settings, чтобы не повторять на каждом старте. Без связи с
    панелью отметка не ставится — попробуем при следующем запуске.
    """
    import db_helpers
    from app_config import app_conf
    from remnawave_manager import remnawave_manager_instance

    result = {'paid': 0, 'trial': 0, 'failed': 0}
    if str(app_conf.get(BACKFILL_SETTING, '0') or '0') == '1':
        return result
    paid, trial = paid_tag(), trial_tag()
    if not (paid or trial):
        return result

    async with db_helpers.get_db_connection_safe() as db:
        async with db.execute(
            """
            SELECT u.remnawave_user_id,
                   EXISTS (SELECT 1 FROM payments p
                           WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded') AS has_paid,
                   COALESCE(u.is_trial_used, 0)
            FROM users u
            WHERE u.remnawave_user_id IS NOT NULL
            """
        ) as cur:
            rows = await cur.fetchall()

    groups: Dict[str, List[int]] = {}
    for rw_id, has_paid, trial_used in rows:
        try:
            uid = int(rw_id)
        except (TypeError, ValueError):
            continue
        if has_paid and paid:
            groups.setdefault(paid, []).append(uid)
        elif not has_paid and int(trial_used or 0) and trial:
            groups.setdefault(trial, []).append(uid)

    for tag, ids in groups.items():
        for chunk in _chunks(ids, 1000):
            stats = await remnawave_manager_instance.bulk_set_user_tag(chunk, tag)
            key = 'paid' if tag == paid else 'trial'
            result[key] += stats.get('synced', 0)
            result['failed'] += stats.get('failed', 0)

    if not result['failed']:
        await db_helpers.async_update_setting(BACKFILL_SETTING, '1')
    logger.info(
        f"[TAGS] разовая расстановка тегов: PAID={result['paid']}, TRIAL={result['trial']}, "
        f"ошибок={result['failed']}"
    )
    return result


def schedule_backfill() -> None:
    """Расстановка тегов в фоне после старта бота."""
    async def _run() -> None:
        try:
            await backfill()
        except Exception as e:
            logger.warning(f"[TAGS] разовая расстановка тегов не удалась: {e}")

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
