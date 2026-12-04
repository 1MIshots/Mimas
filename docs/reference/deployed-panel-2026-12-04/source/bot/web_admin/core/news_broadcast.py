"""Рассылка новостей: журнал по каждому TG ID, пауза/старт/стоп, продолжение после рестарта."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any

from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from app_config import app_conf
from button_helpers import btn
from db_helpers import utc_now_iso
from src.telegram_bot_factory import make_aiogram_bot
from tg_sender import async_get_bot_token
from web_admin.async_db import (
    async_execute_db,
    async_execute_many,
    async_query_db,
)

logger = logging.getLogger(__name__)

STATUS_RUNNING = 'running'
STATUS_PAUSED = 'paused'
STATUS_CANCELLED = 'cancelled'
STATUS_COMPLETED = 'completed'
STATUS_FAILED = 'failed'

REC_PENDING = 'pending'
REC_IN_FLIGHT = 'in_flight'
REC_SENT = 'sent'
REC_FAILED = 'failed'
REC_SKIPPED = 'skipped'

_workers: dict[str, asyncio.Task] = {}
_claim_locks: dict[str, asyncio.Lock] = {}


def _lock_for(task_id: str) -> asyncio.Lock:
    lock = _claim_locks.get(task_id)
    if lock is None:
        lock = asyncio.Lock()
        _claim_locks[task_id] = lock
    return lock


_RECIPIENTS_DDL = """
        CREATE TABLE IF NOT EXISTS news_task_recipients (
            task_id TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT,
            updated_at TEXT,
            PRIMARY KEY (task_id, telegram_id)
        )
        """


async def ensure_news_broadcast_schema() -> None:
    await async_execute_db(_RECIPIENTS_DDL, ())
    try:
        cols_rows = await async_query_db("PRAGMA table_info(news_task_recipients)")
        cols = {str(r.get('name') or '') for r in (cols_rows or [])}
        needed = {'task_id', 'telegram_id', 'status'}
        if cols and not needed.issubset(cols):
            logger.warning("[NEWS] Схема news_task_recipients неполная (%s) — пересоздаём", cols)
            try:
                await async_execute_db("DROP TABLE IF EXISTS news_task_recipients_old", ())
                await async_execute_db(
                    "ALTER TABLE news_task_recipients RENAME TO news_task_recipients_old",
                    (),
                )
            except Exception:
                await async_execute_db("DROP TABLE IF EXISTS news_task_recipients", ())
            await async_execute_db(_RECIPIENTS_DDL, ())
    except Exception as e:
        logger.warning("[NEWS] Не удалось проверить схему recipients: %s", e)
    try:
        await async_execute_db(
            "CREATE INDEX IF NOT EXISTS idx_ntr_task_status ON news_task_recipients(task_id, status)",
            (),
        )
    except Exception:
        pass
    for col, ddl in (
        ('payload_json', "ALTER TABLE news_tasks ADD COLUMN payload_json TEXT"),
        ('news_text', "ALTER TABLE news_tasks ADD COLUMN news_text TEXT"),
    ):
        try:
            await async_execute_db(ddl, ())
        except Exception:
            pass


def _payload_from_flags(
    *,
    add_renew_btn: bool,
    add_free_renew_btn: bool,
    add_referral_btn: bool,
    add_partner_btn: bool = False,
    send_ins_video: bool,
    add_website_btn: bool,
    add_devices_btn: bool,
    add_device_upgrade_btn: bool,
    add_traffic_renewal_btn: bool = False,
    add_promo_btn: bool = False,
    custom_btn_text: str,
    custom_btn_url: str,
    media_kind: str | None,
    media_file_id: str | None,
) -> dict[str, Any]:
    return {
        'add_renew_btn': bool(add_renew_btn),
        'add_free_renew_btn': bool(add_free_renew_btn),
        'add_referral_btn': bool(add_referral_btn),
        'add_partner_btn': bool(add_partner_btn),
        'send_ins_video': bool(send_ins_video),
        'add_website_btn': bool(add_website_btn),
        'add_devices_btn': bool(add_devices_btn),
        'add_device_upgrade_btn': bool(add_device_upgrade_btn),
        'add_traffic_renewal_btn': bool(add_traffic_renewal_btn),
        'add_promo_btn': bool(add_promo_btn),
        'custom_btn_text': custom_btn_text or '',
        'custom_btn_url': custom_btn_url or '',
        'media_kind': media_kind or '',
        'media_file_id': media_file_id or '',
    }


def _ids_from_payload(payload: dict[str, Any] | None) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for raw in (payload or {}).get('user_ids') or []:
        try:
            uid = int(raw)
        except (TypeError, ValueError):
            continue
        if uid in seen:
            continue
        seen.add(uid)
        ids.append(uid)
    return ids


async def _insert_recipients(task_id: str, ids: list[int], now: str | None = None) -> int:
    """Пишет pending-получателей и возвращает, сколько строк реально в журнале."""
    if not ids:
        return 0
    now = now or utc_now_iso()
    rows = [(task_id, uid, REC_PENDING, now) for uid in ids]
    sql = (
        "INSERT OR IGNORE INTO news_task_recipients "
        "(task_id, telegram_id, status, updated_at) VALUES (?, ?, ?, ?)"
    )
    async def _count() -> int:
        check = await async_query_db(
            "SELECT COUNT(*) AS cnt FROM news_task_recipients WHERE task_id = ?",
            (task_id,),
            one=True,
        )
        return int((check or {}).get('cnt') or 0)

    async def _insert_one_by_one() -> None:
        for row in rows:
            try:
                await async_execute_db(sql, row)
            except Exception as e2:
                logger.warning("[NEWS] %s: INSERT %s: %s", task_id, row[1], e2)

    try:
        await async_execute_many(sql, rows)
    except Exception as e:
        logger.warning("[NEWS] %s: пакетная запись получателей не удалась (%s), пишем по одному", task_id, e)
        await _insert_one_by_one()
    n = await _count()
    if n <= 0:
        logger.warning("[NEWS] %s: после пакета в журнале 0 строк, пишем по одному", task_id)
        await _insert_one_by_one()
        n = await _count()
    return n


async def _try_reseed_recipients(task_id: str) -> int:
    """Если журнал пуст, восстанавливает получателей из payload.user_ids."""
    existing = await async_query_db(
        "SELECT COUNT(*) AS cnt FROM news_task_recipients WHERE task_id = ?",
        (task_id,),
        one=True,
    )
    if int((existing or {}).get('cnt') or 0) > 0:
        return 0
    row = await async_query_db(
        "SELECT payload_json FROM news_tasks WHERE task_id = ?",
        (task_id,),
        one=True,
    )
    if not row:
        return 0
    try:
        payload = json.loads(row.get('payload_json') or '{}')
    except Exception:
        payload = {}
    ids = _ids_from_payload(payload if isinstance(payload, dict) else {})
    if not ids:
        return 0
    n = await _insert_recipients(task_id, ids)
    if n:
        logger.info("[NEWS] %s: восстановили %s получателей из payload", task_id, n)
    return n


def _get_quart_app():
    try:
        from quart import current_app
        return current_app._get_current_object()
    except Exception:
        return None


async def create_news_task(
    *,
    user_ids: list,
    news_text: str,
    **flags,
) -> str:
    """Создаёт задачу + получателей (pending) и сразу запускает воркер."""
    await ensure_news_broadcast_schema()
    ids: list[int] = []
    seen: set[int] = set()
    for raw in user_ids:
        try:
            uid = int(raw)
        except (TypeError, ValueError):
            continue
        if uid in seen:
            continue
        seen.add(uid)
        ids.append(uid)
    if not ids:
        raise ValueError('Нет получателей')

    task_id = f"news_{int(time.time())}"
    now = utc_now_iso()
    payload = _payload_from_flags(**flags)
    payload['user_ids'] = ids
    await async_execute_db(
        "INSERT INTO news_tasks (task_id, user_count, status, created_at, news_text, payload_json, "
        "success_count, failed_count) VALUES (?, ?, ?, ?, ?, ?, 0, 0)",
        (task_id, len(ids), STATUS_RUNNING, now, news_text, json.dumps(payload, ensure_ascii=False)),
    )
    inserted = await _insert_recipients(task_id, ids, now)
    if inserted != len(ids):
        logger.error("[NEWS] %s: в журнал попало %s из %s получателей", task_id, inserted, len(ids))
    if inserted <= 0:
        await async_execute_db(
            "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
            (
                STATUS_FAILED,
                json.dumps({'error': 'Не удалось записать получателей рассылки'}, ensure_ascii=False),
                now,
                task_id,
            ),
        )
        raise RuntimeError('Не удалось записать получателей рассылки')
    logger.info("[NEWS] %s: создана, получателей %s", task_id, inserted)
    start_news_worker(task_id)
    return task_id


def start_news_worker(task_id: str) -> None:
    existing = _workers.get(task_id)
    if existing and not existing.done():
        return
    app = _get_quart_app()

    async def _runner():
        if app is not None:
            async with app.app_context():
                await _run_news_worker(task_id)
        else:
            await _run_news_worker(task_id)

    _workers[task_id] = asyncio.create_task(_runner())
    logger.info("[NEWS] Воркер запущен: %s", task_id)


async def resume_orphaned_news_tasks() -> None:
    """После рестарта: хвост in_flight не шлём повторно; running с payload — продолжаем."""
    await ensure_news_broadcast_schema()
    now = utc_now_iso()
    try:
        stuck = await async_query_db(
            "SELECT task_id, COUNT(*) AS cnt FROM news_task_recipients "
            "WHERE status = ? GROUP BY task_id",
            (REC_IN_FLIGHT,),
        )
    except Exception as e:
        logger.warning("[NEWS] resume: не удалось прочитать in_flight: %s", e)
        stuck = []
    for row in stuck or []:
        tid = row['task_id']
        n = int(row['cnt'] or 0)
        if n:
            await async_execute_db(
                "UPDATE news_task_recipients SET status = ?, error = ?, updated_at = ? "
                "WHERE task_id = ? AND status = ?",
                (REC_SKIPPED, 'прервано рестартом, повторно не отправлено', now, tid, REC_IN_FLIGHT),
            )
            logger.info("[NEWS] %s: %s in_flight → skipped (без повтора)", tid, n)

    running = await async_query_db(
        "SELECT task_id, payload_json FROM news_tasks WHERE status = ?",
        (STATUS_RUNNING,),
    )
    for row in running or []:
        tid = row['task_id']
        payload = (row.get('payload_json') or '').strip()
        if not payload:
            await async_execute_db(
                "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                (
                    STATUS_FAILED,
                    json.dumps({'error': 'Прервано рестартом: список получателей не сохранён'}, ensure_ascii=False),
                    now,
                    tid,
                ),
            )
            logger.info("[NEWS] %s: старая задача без payload → failed", tid)
            continue
        pending = await async_query_db(
            "SELECT COUNT(*) AS cnt FROM news_task_recipients WHERE task_id = ? AND status = ?",
            (tid, REC_PENDING),
            one=True,
        )
        pending_n = int((pending or {}).get('cnt') or 0)
        if pending_n <= 0:
            pending_n = await _try_reseed_recipients(tid)
        if pending_n <= 0:
            await _finalize_if_idle(tid)
            continue
        logger.info("[NEWS] Продолжаем рассылку %s после рестарта", tid)
        start_news_worker(tid)


async def get_task_progress(task_id: str) -> dict[str, Any] | None:
    task = await async_query_db(
        "SELECT task_id, status, user_count, success_count, failed_count, news_text, "
        "created_at, completed_at, payload_json FROM news_tasks WHERE task_id = ?",
        (task_id,),
        one=True,
    )
    if not task:
        return None
    return await _attach_progress(dict(task))


async def list_tasks_progress(limit: int = 20) -> list[dict[str, Any]]:
    rows = await async_query_db(
        "SELECT task_id, status, user_count, success_count, failed_count, news_text, "
        "created_at, completed_at, payload_json FROM news_tasks ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    out = []
    for row in rows or []:
        out.append(await _attach_progress(dict(row)))
    return out


async def _attach_progress(task: dict[str, Any]) -> dict[str, Any]:
    tid = task['task_id']
    counts = {'pending': 0, 'in_flight': 0, 'sent': 0, 'failed': 0, 'skipped': 0}
    try:
        rows = await async_query_db(
            "SELECT status, COUNT(*) AS cnt FROM news_task_recipients WHERE task_id = ? GROUP BY status",
            (tid,),
        )
        for row in rows or []:
            st = str(row.get('status') or '')
            if not st:
                continue
            cnt = row.get('cnt')
            if cnt is None:
                for key, val in row.items():
                    if key != 'status':
                        cnt = val
                        break
            counts[st] = int(cnt or 0)
    except Exception:
        counts['sent'] = int(task.get('success_count') or 0)
        counts['failed'] = int(task.get('failed_count') or 0)
    rec_total = sum(counts.values())
    total = int(task.get('user_count') or 0) or rec_total
    sent = counts.get('sent', 0)
    failed = counts.get('failed', 0)
    skipped = counts.get('skipped', 0)
    pending = counts.get('pending', 0)
    in_flight = counts.get('in_flight', 0)
    if rec_total == 0:
        sent = int(task.get('success_count') or 0)
        failed = int(task.get('failed_count') or 0)
    done = sent + failed + skipped
    # Не пугать, если рассылка уже посчитана как успешная/с ошибками
    empty_journal = (
        rec_total == 0
        and total > 0
        and sent == 0
        and failed == 0
        and done == 0
    )
    task['progress'] = {
        'sent': sent,
        'failed': failed,
        'skipped': skipped,
        'pending': pending,
        'in_flight': in_flight,
        'queued': pending + in_flight,
        'done': done,
        'total': total,
        'ok_pct': round(100.0 * sent / total, 2) if total else 0,
        'fail_pct': round(100.0 * failed / total, 2) if total else 0,
        'done_pct': round(100.0 * done / total, 2) if total else 0,
        'empty_journal': empty_journal,
        'controllable': bool((task.get('payload_json') or '').strip()) or pending > 0 or in_flight > 0,
    }
    return task


async def set_task_control(task_id: str, action: str) -> dict[str, Any]:
    """pause | resume | cancel."""
    await ensure_news_broadcast_schema()
    task = await async_query_db("SELECT * FROM news_tasks WHERE task_id = ?", (task_id,), one=True)
    if not task:
        raise ValueError('Задача не найдена')
    has_payload = bool((task.get('payload_json') or '').strip())
    status = task['status']
    now = utc_now_iso()

    if action == 'pause':
        if status != STATUS_RUNNING:
            raise ValueError('Остановить можно только выполняющуюся задачу')
        await async_execute_db(
            "UPDATE news_tasks SET status = ? WHERE task_id = ?",
            (STATUS_PAUSED, task_id),
        )
        return await get_task_progress(task_id)

    if action == 'resume':
        if status not in (STATUS_PAUSED, STATUS_RUNNING):
            raise ValueError('Запустить можно только остановленную задачу')
        if not has_payload:
            raise ValueError('Этой задачей нельзя управлять: получатели не сохранены')
        await async_execute_db(
            "UPDATE news_tasks SET status = ? WHERE task_id = ?",
            (STATUS_RUNNING, task_id),
        )
        start_news_worker(task_id)
        return await get_task_progress(task_id)

    if action == 'cancel':
        if status not in (STATUS_RUNNING, STATUS_PAUSED):
            raise ValueError('Прекратить можно только активную задачу')
        await async_execute_db(
            "UPDATE news_tasks SET status = ?, completed_at = ? WHERE task_id = ?",
            (STATUS_CANCELLED, now, task_id),
        )
        await async_execute_db(
            "UPDATE news_task_recipients SET status = ?, error = ?, updated_at = ? "
            "WHERE task_id = ? AND status IN (?, ?)",
            (REC_SKIPPED, 'задача прекращена', now, task_id, REC_PENDING, REC_IN_FLIGHT),
        )
        await _refresh_task_counts(task_id)
        return await get_task_progress(task_id)

    raise ValueError('Неизвестное действие')


async def _task_status(task_id: str) -> str | None:
    row = await async_query_db(
        "SELECT status FROM news_tasks WHERE task_id = ?", (task_id,), one=True
    )
    return row['status'] if row else None


async def _claim_next(task_id: str) -> int | None:
    async with _lock_for(task_id):
        row = await async_query_db(
            "SELECT telegram_id FROM news_task_recipients "
            "WHERE task_id = ? AND status = ? LIMIT 1",
            (task_id, REC_PENDING),
            one=True,
        )
        if not row:
            return None
        uid = int(row['telegram_id'])
        now = utc_now_iso()
        n = await async_execute_db(
            "UPDATE news_task_recipients SET status = ?, updated_at = ? "
            "WHERE task_id = ? AND telegram_id = ? AND status = ?",
            (REC_IN_FLIGHT, now, task_id, uid, REC_PENDING),
        )
        if n == 0:
            return None
        return uid


async def _mark_recipient(task_id: str, uid: int, status: str, error: str | None = None) -> None:
    now = utc_now_iso()
    await async_execute_db(
        "UPDATE news_task_recipients SET status = ?, error = ?, updated_at = ? "
        "WHERE task_id = ? AND telegram_id = ?",
        (status, error, now, task_id, uid),
    )
    await _refresh_task_counts(task_id)


async def _refresh_task_counts(task_id: str) -> None:
    row = await async_query_db(
        "SELECT "
        "SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed "
        "FROM news_task_recipients WHERE task_id = ?",
        (task_id,),
        one=True,
    )
    sent = int((row or {}).get('sent') or 0)
    failed = int((row or {}).get('failed') or 0)
    await async_execute_db(
        "UPDATE news_tasks SET success_count = ?, failed_count = ? WHERE task_id = ?",
        (sent, failed, task_id),
    )


async def _finalize_if_idle(task_id: str) -> None:
    status = await _task_status(task_id)
    if status not in (STATUS_RUNNING, STATUS_PAUSED):
        return
    rec_total = await async_query_db(
        "SELECT COUNT(*) AS cnt FROM news_task_recipients WHERE task_id = ?",
        (task_id,),
        one=True,
    )
    if int((rec_total or {}).get('cnt') or 0) <= 0:
        seeded = await _try_reseed_recipients(task_id)
        if seeded > 0:
            return
        now = utc_now_iso()
        await async_execute_db(
            "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
            (
                STATUS_FAILED,
                json.dumps(
                    {'error': 'Журнал получателей пуст: рассылка не выполнялась'},
                    ensure_ascii=False,
                ),
                now,
                task_id,
            ),
        )
        logger.error("[NEWS] %s: пустой журнал — статус failed, не completed", task_id)
        return
    left = await async_query_db(
        "SELECT COUNT(*) AS cnt FROM news_task_recipients "
        "WHERE task_id = ? AND status IN (?, ?)",
        (task_id, REC_PENDING, REC_IN_FLIGHT),
        one=True,
    )
    if int((left or {}).get('cnt') or 0) > 0:
        return
    now = utc_now_iso()
    await _refresh_task_counts(task_id)
    errors = await async_query_db(
        "SELECT telegram_id, error FROM news_task_recipients "
        "WHERE task_id = ? AND status = ? LIMIT 100",
        (task_id, REC_FAILED),
    )
    error_data = {
        'failed_users': [{'telegram_id': r['telegram_id']} for r in (errors or [])],
        'failed_user_ids': [r['telegram_id'] for r in (errors or [])],
        'error_details': [(r.get('error') or '')[:200] for r in (errors or [])],
        'total_errors': int((await async_query_db(
            "SELECT COUNT(*) AS cnt FROM news_task_recipients WHERE task_id = ? AND status = ?",
            (task_id, REC_FAILED), one=True,
        ) or {}).get('cnt') or 0),
    }
    await async_execute_db(
        "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
        (STATUS_COMPLETED, json.dumps(error_data, ensure_ascii=False), now, task_id),
    )
    logger.info("[NEWS] Задача %s завершена", task_id)


def _build_markup(payload: dict[str, Any]) -> InlineKeyboardMarkup:
    buttons = []
    if payload.get('add_renew_btn'):
        buttons.append([btn('btn_renew_sub', callback_data='renew_choose_payment')])
    if payload.get('add_traffic_renewal_btn'):
        buttons.append([btn('btn_traffic_renewal', callback_data='traffic_renewal_choose_payment')])
    if payload.get('add_free_renew_btn'):
        buttons.append([btn('btn_free_renew', callback_data='admin_renew_REDACTED_CONFIG_VALUE_free')])
    if payload.get('add_referral_btn') and str(app_conf.get('referral_program_enabled', '1')) == '1':
        buttons.append([btn('btn_referral', callback_data='referral_program')])
    if payload.get('add_partner_btn'):
        buttons.append([btn('btn_partner_program', callback_data='partner_program')])
    if payload.get('add_website_btn'):
        buttons.append([btn('btn_website_access', callback_data='website_access')])
    if payload.get('add_devices_btn'):
        buttons.append([btn('btn_my_devices', callback_data='my_devices')])
    if payload.get('add_device_upgrade_btn'):
        buttons.append([btn('btn_device_upgrade', callback_data='device_upgrade_start')])
    if payload.get('add_promo_btn'):
        buttons.append([btn('btn_activate_code', callback_data='activate_promo_code_prompt')])
    custom_text = (payload.get('custom_btn_text') or '').strip()
    custom_url = (payload.get('custom_btn_url') or '').strip()
    if custom_text and custom_url.startswith(('http://', 'https://')):
        buttons.append([InlineKeyboardButton(text=custom_text, url=custom_url)])
    buttons.append([btn('btn_back_to_main', callback_data='back_to_main')])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _run_news_worker(task_id: str) -> None:
    logger.info("[NEWS] Старт воркера %s", task_id)
    try:
        row = await async_query_db("SELECT * FROM news_tasks WHERE task_id = ?", (task_id,), one=True)
        if not row:
            return
        try:
            payload = json.loads(row.get('payload_json') or '{}')
        except Exception:
            payload = {}
        news_text = row.get('news_text') or ''
        if not news_text:
            await async_execute_db(
                "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                (STATUS_FAILED, json.dumps({'error': 'Пустой текст новости'}), utc_now_iso(), task_id),
            )
            return

        bot_token = await async_get_bot_token()
        if not bot_token:
            await async_execute_db(
                "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                (STATUS_FAILED, json.dumps({'error': 'Bot token not found'}), utc_now_iso(), task_id),
            )
            return

        reply_markup = _build_markup(payload)
        media_kind = (payload.get('media_kind') or '').strip().lower()
        media_file_id = (payload.get('media_file_id') or '').strip()
        send_ins_video = bool(payload.get('send_ins_video'))

        video_file_id = None
        video_path = None
        if send_ins_video:
            try:
                row_fid = await async_query_db(
                    "SELECT value FROM settings WHERE key = 'ins_video_file_id'", (), one=True
                )
                video_file_id = row_fid['value'] if row_fid and row_fid['value'] else None
                project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                candidate = os.path.join(project_root, 'ins.mp4')
                if os.path.isfile(candidate):
                    video_path = candidate
            except Exception:
                pass

        from web_admin.routes.news import (
            TG_CAPTION_LIMIT,
            _load_news_user_vars,
            _news_text_has_vars,
            _render_news_text,
        )

        pending_ids_row = await async_query_db(
            "SELECT telegram_id FROM news_task_recipients WHERE task_id = ? AND status = ?",
            (task_id, REC_PENDING),
        )
        pending_ids = [r['telegram_id'] for r in (pending_ids_row or [])]
        if not pending_ids:
            seeded = await _try_reseed_recipients(task_id)
            if seeded:
                pending_ids_row = await async_query_db(
                    "SELECT telegram_id FROM news_task_recipients WHERE task_id = ? AND status = ?",
                    (task_id, REC_PENDING),
                )
                pending_ids = [r['telegram_id'] for r in (pending_ids_row or [])]
        logger.info("[NEWS] %s: в очереди %s", task_id, len(pending_ids))
        vars_by_uid: dict[int, dict[str, str]] = {}
        if _news_text_has_vars(news_text):
            vars_by_uid = await _load_news_user_vars(pending_ids)

        proxy_url = (app_conf.get('telegram_proxy_url') or '').strip() or None
        bot = make_aiogram_bot(bot_token, proxy_url)
        semaphore = asyncio.Semaphore(3)

        async def _send_media(uid: int, caption: str | None):
            kwargs = {'parse_mode': 'HTML', 'reply_markup': reply_markup} if caption is not None else {}
            if caption is not None:
                kwargs['caption'] = caption
            if media_kind == 'photo':
                await bot.send_photo(uid, media_file_id, **kwargs)
            elif media_kind == 'animation':
                await bot.send_animation(uid, media_file_id, **kwargs)
            elif media_kind == 'video':
                await bot.send_video(uid, media_file_id, **kwargs)

        async def deliver(uid: int) -> None:
            async with semaphore:
                if await _task_status(task_id) != STATUS_RUNNING:
                    await _mark_recipient(task_id, uid, REC_PENDING)
                    return
                try:
                    user_vars = vars_by_uid.get(uid) or {}
                    user_text = _render_news_text(
                        news_text,
                        user_id=uid,
                        partner_code=user_vars.get('partner_code', ''),
                        uuid=user_vars.get('uuid', ''),
                    )
                    user_inline = bool(media_file_id) and len(user_text) <= TG_CAPTION_LIMIT
                    user_separate = bool(media_file_id) and not user_inline
                    await asyncio.sleep(0.1)

                    if send_ins_video:
                        try:
                            caption = "📹 Пожалуйста, внимательно посмотрите короткую видео‑инструкцию перед началом!"
                            if video_file_id:
                                await bot.send_video(uid, video_file_id, caption=caption)
                                await asyncio.sleep(0.1)
                            elif video_path:
                                await bot.send_video(uid, FSInputFile(video_path), caption=caption)
                                await asyncio.sleep(0.1)
                        except Exception as ve:
                            logger.warning("[NEWS] Видео %s: %s", uid, ve)

                    if user_separate:
                        try:
                            await _send_media(uid, None)
                            await asyncio.sleep(0.1)
                        except Exception as me:
                            logger.warning("[NEWS] Медиа %s: %s", uid, me)

                    last_err = 'unknown'
                    for attempt in range(3):
                        try:
                            if user_inline:
                                await _send_media(uid, user_text)
                            else:
                                await bot.send_message(
                                    uid,
                                    user_text,
                                    reply_markup=reply_markup,
                                    parse_mode='HTML',
                                    disable_web_page_preview=True,
                                )
                            await _mark_recipient(task_id, uid, REC_SENT)
                            return
                        except Exception as e:
                            last_err = str(e)
                            if any(x in last_err for x in ('Flood control', 'Too Many Requests', 'retry after')):
                                m = re.search(r'retry after (\d+)', last_err, re.IGNORECASE)
                                wait = int(m.group(1)) + 1 if m else (1.0 * (2 ** attempt))
                                logger.warning("[NEWS] Flood %s, ждём %s с", uid, wait)
                                await asyncio.sleep(wait)
                                if attempt < 2:
                                    continue
                            break
                    await _mark_recipient(task_id, uid, REC_FAILED, last_err[:300])
                except Exception as e:
                    await _mark_recipient(task_id, uid, REC_FAILED, str(e)[:300])

        while True:
            st = await _task_status(task_id)
            if st != STATUS_RUNNING:
                logger.info("[NEWS] Воркер %s остановился, статус=%s", task_id, st)
                break
            uid = await _claim_next(task_id)
            if uid is None:
                await _finalize_if_idle(task_id)
                break
            await deliver(uid)

        try:
            await bot.session.close()
        except Exception:
            pass
    except Exception as e:
        logger.error("[NEWS] Критическая ошибка воркера %s: %s", task_id, e, exc_info=True)
        try:
            await async_execute_db(
                "UPDATE news_tasks SET status = ?, error_details = ?, completed_at = ? WHERE task_id = ?",
                (STATUS_FAILED, json.dumps({'error': str(e)}), utc_now_iso(), task_id),
            )
        except Exception:
            pass
    finally:
        _workers.pop(task_id, None)
        _claim_locks.pop(task_id, None)
