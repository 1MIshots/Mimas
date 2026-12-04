"""Отдельный бот уведомлений админки: топики в личке, без основного VPN-бота.

Токен: сначала REDACTED_CONFIG_VALUE в .env, иначе settings.REDACTED_CONFIG_VALUE (админка токен не редактирует).
Получатели — admin_ids, кто нажал /start.
Топики создаются в личке каждого админа при первом /start.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from typing import Any, Optional

import httpx
import pytz
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from loguru import logger

from app_config import app_conf
from src.telegram_bot_factory import make_aiogram_bot
from web_admin.async_db import async_execute_db, async_query_db

SETTING_TOKEN = 'REDACTED_CONFIG_VALUE'
ENV_TOKEN = 'REDACTED_CONFIG_VALUE'

# key, title, icon_color (разрешённые Telegram RGB)
TOPIC_DEFS: tuple[tuple[str, str, int], ...] = (
    ('status', '🟢 Статус системы', 0x8EEE98),
    ('backup', '💾 Бекап', 0x6FB9F0),
    ('ip', '🛡️ IP Control', 0xFB6F5F),
    ('hwid', '🔐 HWID Control', 0xFFD67E),
    ('remnawave', '📡 Remnawave', 0xCB86DB),
    ('nodes', '🔴 Ноды', 0xFF93B2),
    ('traffic', '📈 Traffic Control', 0x6FB9F0),
)

_TOPIC_TITLES = {k: title for k, title, _ in TOPIC_DEFS}
_CB_STATUS_REFRESH = 'nb:st:r'


def _status_refresh_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='🔄 Обновить', callback_data=_CB_STATUS_REFRESH),
    ]])

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notify_bot_topics (
    admin_telegram_id INTEGER NOT NULL,
    topic_key TEXT NOT NULL,
    thread_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (admin_telegram_id, topic_key)
)
"""

_bot: Optional[Bot] = None
_poll_task: Optional[asyncio.Task] = None
_stop = asyncio.Event()
_scheduler = None
_schema_ready = False


def bind_notify_scheduler(scheduler) -> None:
    global _scheduler
    _scheduler = scheduler


async def ensure_schema() -> None:
    global _schema_ready
    if _schema_ready:
        return
    await async_execute_db(_SCHEMA_SQL)
    _schema_ready = True


def parse_admin_ids(raw: Any) -> list[int]:
    text = (str(raw) if raw is not None else '').strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            out: list[int] = []
            for x in parsed:
                try:
                    out.append(int(x))
                except (TypeError, ValueError):
                    continue
            return out
    except (json.JSONDecodeError, TypeError):
        pass
    out = []
    for part in text.replace(';', ',').split(','):
        p = part.strip()
        if p.isdigit():
            out.append(int(p))
    return out


async def load_admin_ids() -> list[int]:
    row = await async_query_db("SELECT value FROM settings WHERE key = 'admin_ids'", (), one=True)
    ids = parse_admin_ids(row['value'] if row else '')
    if ids:
        return ids
    try:
        bk = await async_query_db("SELECT admin_telegram_id FROM backup_settings LIMIT 1", (), one=True)
        raw = (bk.get('admin_telegram_id') or '').strip() if bk else ''
        if raw.isdigit():
            return [int(raw)]
    except Exception:
        pass
    return []


async def get_notify_token() -> str:
    env_token = (os.getenv(ENV_TOKEN) or '').strip()
    if env_token:
        return env_token
    row = await async_query_db("SELECT value FROM settings WHERE key = ?", (SETTING_TOKEN,), one=True)
    token = (row.get('value') or '').strip() if row else ''
    if token:
        return token
    return (app_conf.get(SETTING_TOKEN) or '').strip()


async def list_topic_rows() -> list[dict]:
    await ensure_schema()
    rows = await async_query_db(
        "SELECT admin_telegram_id, topic_key, thread_id FROM notify_bot_topics",
    )
    return [dict(r) for r in (rows or [])]


async def has_recipients(topic_key: str) -> bool:
    if not await get_notify_token():
        return False
    admin_ids = set(await load_admin_ids())
    if not admin_ids:
        return False
    await ensure_schema()
    rows = await async_query_db(
        "SELECT admin_telegram_id FROM notify_bot_topics WHERE topic_key = ?",
        (topic_key,),
    )
    for row in rows or []:
        try:
            if int(row['admin_telegram_id']) in admin_ids:
                return True
        except (TypeError, ValueError, KeyError):
            continue
    return False


async def notify_status_for_ui() -> dict[str, Any]:
    token = await get_notify_token()
    admin_ids = await load_admin_ids()
    rows = await list_topic_rows()
    by_admin: dict[int, set[str]] = {}
    for row in rows:
        try:
            aid = int(row['admin_telegram_id'])
        except (TypeError, ValueError):
            continue
        by_admin.setdefault(aid, set()).add(str(row.get('topic_key') or ''))
    needed = {k for k, _, _ in TOPIC_DEFS}
    admins = []
    for aid in admin_ids:
        have = by_admin.get(aid, set())
        admins.append({
            'id': aid,
            'ready': needed <= have,
            'topics': len(have & needed),
            'total': len(needed),
        })
    return {
        'token_set': bool(token),
        'polling': _poll_task is not None and not _poll_task.done(),
        'admins': admins,
        'topics': [{'key': k, 'title': t} for k, t, _ in TOPIC_DEFS],
    }


def _proxy_url() -> Optional[str]:
    return (app_conf.get('telegram_proxy_url') or '').strip() or None


async def _close_bot() -> None:
    global _bot
    bot = _bot
    _bot = None
    if bot is None:
        return
    try:
        await bot.session.close()
    except Exception:
        pass


async def _get_or_make_bot() -> Optional[Bot]:
    global _bot
    token = await get_notify_token()
    if not token:
        return None
    if _bot is not None:
        return _bot
    _bot = make_aiogram_bot(token, _proxy_url())
    return _bot


async def _saved_thread(admin_id: int, topic_key: str) -> Optional[int]:
    await ensure_schema()
    row = await async_query_db(
        "SELECT thread_id FROM notify_bot_topics WHERE admin_telegram_id = ? AND topic_key = ?",
        (admin_id, topic_key),
        one=True,
    )
    if not row:
        return None
    try:
        return int(row['thread_id'])
    except (TypeError, ValueError):
        return None


async def _save_thread(admin_id: int, topic_key: str, thread_id: int) -> None:
    await ensure_schema()
    now = datetime.now(pytz.timezone('Europe/Moscow')).strftime('%Y-%m-%d %H:%M:%S')
    await async_execute_db(
        "INSERT OR REPLACE INTO notify_bot_topics "
        "(admin_telegram_id, topic_key, thread_id, created_at) VALUES (?, ?, ?, ?)",
        (admin_id, topic_key, int(thread_id), now),
    )


async def _create_topic(bot: Bot, admin_id: int, key: str, title: str, color: int) -> int:
    topic = await bot.create_forum_topic(
        chat_id=admin_id,
        name=title,
        icon_color=color,
    )
    thread_id = int(topic.message_thread_id)
    await _save_thread(admin_id, key, thread_id)
    logger.info(f"[NOTIFY-BOT] топик {key}={thread_id} для {admin_id}")
    return thread_id


async def _revive_topic(bot: Bot, admin_id: int, thread_id: int) -> bool:
    """После очистки чата топики пропадают в UI — сообщение возвращает их в список."""
    try:
        await bot.send_message(
            admin_id,
            '·',
            message_thread_id=thread_id,
            disable_notification=True,
        )
        return True
    except TelegramBadRequest:
        return False


async def ensure_topics_for_admin(bot: Bot, admin_id: int) -> dict[str, int]:
    """Создаёт только недостающие топики. Существующие не трогает (без «точек»)."""
    created: dict[str, int] = {}
    for key, title, color in TOPIC_DEFS:
        existing = await _saved_thread(admin_id, key)
        if existing:
            created[key] = existing
            continue
        try:
            created[key] = await _create_topic(bot, admin_id, key, title, color)
        except TelegramBadRequest as e:
            logger.error(f"[NOTIFY-BOT] createForumTopic {key} chat={admin_id}: {e}")
            raise
    return created


async def restore_topics() -> dict[str, Any]:
    """Оживить топики после очистки чата: пинг или создание заново + один статус."""
    bot = await _get_or_make_bot()
    if bot is None:
        return {'ok': False, 'error': 'Токен бота уведомлений не задан'}
    admin_ids = await load_admin_ids()
    if not admin_ids:
        return {'ok': False, 'error': 'Список admin_ids пуст'}
    revived = 0
    created = 0
    failed = 0
    errors: list[str] = []
    for aid in admin_ids:
        for key, title, color in TOPIC_DEFS:
            existing = await _saved_thread(aid, key)
            if existing and await _revive_topic(bot, aid, existing):
                revived += 1
                continue
            try:
                await _create_topic(bot, aid, key, title, color)
                created += 1
            except TelegramForbiddenError:
                failed += 1
                errors.append(f'{aid}: бот не может писать (нужен /start)')
            except Exception as e:
                failed += 1
                errors.append(f'{aid}/{key}: {e}')
                logger.warning(f"[NOTIFY-BOT] restore {aid}/{key}: {e}")
        status_thread = await _saved_thread(aid, 'status')
        if status_thread:
            status_text = await build_system_status_text()
            if status_text:
                await _send_one(
                    bot,
                    aid,
                    status_thread,
                    text=status_text,
                    reply_markup=_status_refresh_kb(),
                )
    return {
        'ok': failed == 0,
        'revived': revived,
        'created': created,
        'failed': failed,
        'admins': len(admin_ids),
        'error': '; '.join(dict.fromkeys(errors)) if errors else '',
    }


async def _handle_start(message: Message, bot: Bot) -> None:
    uid = message.from_user.id if message.from_user else 0
    admin_ids = await load_admin_ids()
    if uid not in admin_ids:
        try:
            await message.answer('Нет доступа. Этот бот только для администраторов.')
        except Exception:
            pass
        return

    me = await bot.get_me()
    if getattr(me, 'has_topics_enabled', None) is False:
        await message.answer(
            'В @BotFather выключите обычный чат и включите <b>Threaded Mode</b> '
            '(Bot Settings → Threads Settings). Затем снова нажмите /start.',
        )
        return

    try:
        topics = await ensure_topics_for_admin(bot, uid)
    except TelegramForbiddenError:
        await message.answer('Не могу писать вам. Нажмите Start ещё раз.')
        return
    except TelegramBadRequest as e:
        err = str(e)
        hint = ''
        if 'FORUM' in err.upper() or 'TOPIC' in err.upper() or 'thread' in err.lower():
            hint = (
                '\n\nВ @BotFather у этого бота включите <b>Threaded Mode</b> '
                'и запретите пользователям создавать топики.'
            )
        await message.answer(f'Не удалось создать топики: {err}{hint}')
        return
    except Exception as e:
        logger.error(f"[NOTIFY-BOT] /start {uid}: {e}", exc_info=True)
        await message.answer(f'Ошибка создания топиков: {e}')
        return

    lines = [
        '<b>Бот уведомлений готов</b>',
        '',
        'Топики в этом чате:',
    ]
    for key, title, _ in TOPIC_DEFS:
        mark = '✓' if key in topics else '—'
        lines.append(f'{mark} {title}')
    lines.append('')
    lines.append('Сюда приходят статус сервера, бекапы, IP/HWID, Remnawave, недоступность нод и Traffic Control.')
    lines.append('Статус — кнопка «Обновить» в топике. Если очистили чат — «Восстановить топики» в админке.')
    await message.answer('\n'.join(lines))


async def _handle_status_refresh(query: CallbackQuery, bot: Bot) -> None:
    uid = query.from_user.id if query.from_user else 0
    if uid not in await load_admin_ids():
        await query.answer('Нет доступа', show_alert=True)
        return
    text = await build_system_status_text()
    if not text:
        await query.answer('Не удалось получить /api/system/stats', show_alert=True)
        return
    msg = query.message
    if msg is None:
        await query.answer()
        return
    try:
        await bot.edit_message_text(
            text,
            chat_id=msg.chat.id,
            message_id=msg.message_id,
            reply_markup=_status_refresh_kb(),
        )
        await query.answer('Обновлено')
    except TelegramBadRequest as e:
        if 'not modified' in str(e).lower():
            await query.answer('Уже актуально')
        else:
            logger.warning(f"[NOTIFY-BOT] refresh edit: {e}")
            await query.answer('Не удалось обновить', show_alert=True)


async def _dispatch_message(message: Message, bot: Bot) -> None:
    text = (message.text or '').strip()
    if not text:
        return
    cmd = text.split()[0].split('@', 1)[0].lower()
    if cmd == '/start':
        await _handle_start(message, bot)


async def _poll_loop() -> None:
    bot = await _get_or_make_bot()
    if bot is None:
        return
    try:
        await bot.delete_webhook(drop_pending_updates=False)
    except Exception as e:
        logger.warning(f"[NOTIFY-BOT] delete_webhook: {e}")

    try:
        me = await bot.get_me()
        logger.info(
            f"[NOTIFY-BOT] polling @{me.username} topics={getattr(me, 'has_topics_enabled', '?')}"
        )
    except Exception as e:
        logger.error(f"[NOTIFY-BOT] getMe: {e}")
        return

    offset = None
    while not _stop.is_set():
        try:
            updates = await bot.get_updates(
                offset=offset,
                timeout=25,
                allowed_updates=['message', 'callback_query'],
            )
        except asyncio.CancelledError:
            break
        except Exception as e:
            if _stop.is_set():
                break
            logger.warning(f"[NOTIFY-BOT] getUpdates: {e}")
            try:
                await asyncio.wait_for(_stop.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
            continue
        for upd in updates:
            offset = upd.update_id + 1
            try:
                if upd.callback_query and (upd.callback_query.data or '') == _CB_STATUS_REFRESH:
                    await _handle_status_refresh(upd.callback_query, bot)
                elif upd.message:
                    await _dispatch_message(upd.message, bot)
            except Exception as e:
                logger.error(f"[NOTIFY-BOT] handle update: {e}", exc_info=True)


def _drop_legacy_status_job() -> None:
    if _scheduler is None:
        return
    try:
        _scheduler.remove_job('notify_bot_status')
    except Exception:
        pass


async def start_notify_bot() -> None:
    global _poll_task
    await ensure_schema()
    await stop_notify_bot()
    _drop_legacy_status_job()
    token = await get_notify_token()
    if not token:
        logger.info("[NOTIFY-BOT] токен пуст — polling не запускаем")
        return
    _stop.clear()
    await _get_or_make_bot()
    _poll_task = asyncio.create_task(_poll_loop(), name='notify-bot-poll')
    logger.info("[NOTIFY-BOT] запущен")


async def stop_notify_bot() -> None:
    global _poll_task
    _stop.set()
    task = _poll_task
    _poll_task = None
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    await _close_bot()


async def restart_notify_bot() -> None:
    try:
        await app_conf.load_settings()
    except Exception:
        pass
    await start_notify_bot()


async def _iter_recipients(topic_key: str) -> list[tuple[int, int]]:
    admin_ids = set(await load_admin_ids())
    await ensure_schema()
    rows = await async_query_db(
        "SELECT admin_telegram_id, thread_id FROM notify_bot_topics WHERE topic_key = ?",
        (topic_key,),
    )
    out: list[tuple[int, int]] = []
    for row in rows or []:
        try:
            aid = int(row['admin_telegram_id'])
            tid = int(row['thread_id'])
        except (TypeError, ValueError, KeyError):
            continue
        if aid in admin_ids:
            out.append((aid, tid))
    return out


async def _send_one(
    bot: Bot,
    chat_id: int,
    thread_id: int,
    *,
    text: Optional[str] = None,
    document_path: Optional[str] = None,
    document_filename: Optional[str] = None,
    caption: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    kwargs: dict[str, Any] = {'message_thread_id': thread_id}
    if reply_markup is not None:
        kwargs['reply_markup'] = reply_markup
    try:
        if document_path:
            await bot.send_document(
                chat_id,
                FSInputFile(document_path, filename=document_filename or os.path.basename(document_path)),
                caption=caption or text,
                **kwargs,
            )
        else:
            await bot.send_message(chat_id, text or '', **kwargs)
        return True
    except TelegramBadRequest as e:
        err = str(e).lower()
        if 'thread' in err or 'topic' in err:
            try:
                if document_path:
                    await bot.send_document(
                        chat_id,
                        FSInputFile(document_path, filename=document_filename or os.path.basename(document_path)),
                        caption=caption or text,
                        reply_to_message_id=thread_id,
                        **kwargs,
                    )
                else:
                    await bot.send_message(
                        chat_id,
                        text or '',
                        reply_to_message_id=thread_id,
                        **kwargs,
                    )
                return True
            except Exception as e2:
                logger.error(f"[NOTIFY-BOT] send retry {chat_id}/{thread_id}: {e2}")
                return False
        logger.error(f"[NOTIFY-BOT] send {chat_id}/{thread_id}: {e}")
        return False
    except Exception as e:
        logger.error(f"[NOTIFY-BOT] send {chat_id}/{thread_id}: {e}")
        return False


async def send_notify(
    topic_key: str,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> int:
    """Отправить текст во все топики kind у admin_ids. Возвращает число доставок."""
    if topic_key not in _TOPIC_TITLES:
        logger.error(f"[NOTIFY-BOT] неизвестный топик {topic_key}")
        return 0
    recipients = await _iter_recipients(topic_key)
    if not recipients:
        logger.warning(f"[NOTIFY-BOT] нет получателей для {topic_key} — админы ещё не нажали /start")
        return 0
    bot = await _get_or_make_bot()
    if bot is None:
        logger.warning("[NOTIFY-BOT] нет токена — отправка пропущена")
        return 0
    sent = 0
    for chat_id, thread_id in recipients:
        if await _send_one(bot, chat_id, thread_id, text=text, reply_markup=reply_markup):
            sent += 1
    return sent


TG_BACKUP_MAX_BYTES = 50 * 1024 * 1024


async def send_backup_archive(path: str, filename: str, caption: str) -> int:
    """ZIP в топик «Бекап». Если больше 50 МБ — только текст, файл не шлём."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    if size > TG_BACKUP_MAX_BYTES:
        mb = size / (1024 * 1024)
        return await send_notify(
            'backup',
            '💾 <b>Бекап слишком много весит</b>\n\n'
            f'Архив {mb:.1f} МБ, лимит Telegram — 50 МБ.\n'
            'Измените способ бекапа на S3-хранилище.',
        )
    return await send_notify_document('backup', path, filename, caption)


async def send_notify_document(
    topic_key: str,
    path: str,
    filename: str,
    caption: str,
) -> int:
    recipients = await _iter_recipients(topic_key)
    if not recipients:
        logger.warning(f"[NOTIFY-BOT] нет получателей для {topic_key}")
        return 0
    bot = await _get_or_make_bot()
    if bot is None:
        return 0
    sent = 0
    for chat_id, thread_id in recipients:
        if await _send_one(
            bot,
            chat_id,
            thread_id,
            document_path=path,
            document_filename=filename,
            caption=caption,
        ):
            sent += 1
    return sent


def _fmt_num(v: Any, digits: int = 1) -> str:
    if v is None:
        return '—'
    try:
        return f'{float(v):.{digits}f}'
    except (TypeError, ValueError):
        return str(v)


async def fetch_xuiweb_system_stats() -> Optional[dict]:
    secret = (os.getenv('APP_SECRET') or '').strip()
    if not secret:
        logger.warning("[NOTIFY-BOT] APP_SECRET пуст — /api/system/stats недоступен")
        return None
    base = (os.getenv('XUIWEB_INTERNAL_URL') or 'REDACTED_CONFIG_VALUE').rstrip('/')
    url = f'{base}/api/system/stats'
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                url,
                headers={
                    'Authorization': f'Bearer {secret}',
                    'X-App-Secret': secret,
                },
            )
        if resp.status_code != 200:
            logger.warning(f"[NOTIFY-BOT] {url} → HTTP {resp.status_code}")
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning(f"[NOTIFY-BOT] {url}: {e}")
        return None


async def build_system_status_text() -> Optional[str]:
    stats = await fetch_xuiweb_system_stats()
    if not stats:
        return None
    now = datetime.now(pytz.timezone('Europe/Moscow')).strftime('%d.%m.%Y %H:%M:%S МСК')
    cores = stats.get('cores') or '—'
    return (
        f'🟢 <b>Статус системы</b>\n\n'
        f'🖥 <b>CPU:</b> {_fmt_num(stats.get("cpu_percent"))}% · {cores} ядер · '
        f'load {_fmt_num(stats.get("load1"), 2)}\n'
        f'💾 <b>RAM:</b> {_fmt_num(stats.get("mem_used_gb"))} / '
        f'{_fmt_num(stats.get("mem_total_gb"))} ГБ ({_fmt_num(stats.get("mem_percent"))}%)\n'
        f'💿 <b>Диск:</b> {_fmt_num(stats.get("disk_used_gb"))} / '
        f'{_fmt_num(stats.get("disk_total_gb"))} ГБ ({_fmt_num(stats.get("disk_percent"))}%)\n\n'
        f'<i>{now}</i>'
    )
