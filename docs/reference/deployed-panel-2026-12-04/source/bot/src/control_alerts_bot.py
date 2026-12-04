"""Polling бота Control alerts: привязка форума командой /link_control_alerts."""
from __future__ import annotations

import asyncio
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from loguru import logger

_polling_task: Optional[asyncio.Task] = None
_dp: Optional[Dispatcher] = None
_bot: Optional[Bot] = None


async def _handle_link_control_alerts(message: Message) -> None:
    chat = message.chat
    if chat.type not in ('supergroup', 'group'):
        await message.reply(
            'Команда работает только в супергруппе. Добавьте бота в форум и вызовите её там.',
        )
        return

    user = message.from_user
    if not user:
        return

    from web_admin.core.control_alerts_telegram import (
        is_control_alerts_setup_admin,
        link_control_alerts_chat,
    )

    if not await is_control_alerts_setup_admin(user.id):
        await message.reply(
            'Нет доступа. Укажите свой TG ID в '
            'Настройки → Основные → Системные → Control alerts.',
        )
        return

    if not getattr(chat, 'is_forum', False):
        await message.reply(
            'В группе должны быть включены топики (форум). '
            'Настройки группы → Тип чата → Форум.',
        )
        return

    await message.reply('Привязка группы и создание топиков…')

    result = await link_control_alerts_chat(int(chat.id))
    if not result.get('ok'):
        err = result.get('error') or 'неизвестная ошибка'
        await message.reply(f'❌ Не удалось: {err}')
        return

    topics = result.get('topics') or {}
    lines = [
        '✅ Группа привязана, топики готовы:',
        f'🌐 IP Control — #{topics.get("ip", "—")}',
        f'📱 HWID Control — #{topics.get("hwid", "—")}',
        f'📶 GB Control — #{topics.get("gb", "—")}',
    ]
    errors = result.get('errors')
    if errors:
        lines.append('')
        lines.append('Частичные ошибки: ' + '; '.join(f'{k}: {v}' for k, v in errors.items()))
    await message.reply('\n'.join(lines))


def _build_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    dp.message.register(_handle_link_control_alerts, Command('link_control_alerts'))
    return dp


async def stop_control_alerts_bot_polling() -> None:
    global _polling_task, _dp, _bot
    task = _polling_task
    _polling_task = None
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f'[CONTROL_ALERTS_BOT] stop polling: {e}')
    if _bot and _bot.session:
        try:
            await _bot.session.close()
        except Exception:
            pass
    _dp = None
    _bot = None


async def start_control_alerts_bot_polling() -> None:
    """Запустить long polling control alerts бота (если задан токен)."""
    global _polling_task, _dp, _bot

    from app_config import app_conf
    from src.telegram_bot_factory import make_aiogram_bot

    await stop_control_alerts_bot_polling()
    await app_conf.load_settings()

    token = str(app_conf.get('REDACTED_CONFIG_VALUE') or '').strip()
    if not token:
        logger.debug('[CONTROL_ALERTS_BOT] токен не задан — polling не запускается')
        return

    proxy_url = (app_conf.get('telegram_proxy_url') or '').strip() or None
    _bot = make_aiogram_bot(token, proxy_url)
    _dp = _build_dispatcher()

    async def _run() -> None:
        assert _dp is not None and _bot is not None
        logger.info('[CONTROL_ALERTS_BOT] polling запущен (/link_control_alerts)')
        try:
            await _dp.start_polling(_bot)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f'[CONTROL_ALERTS_BOT] polling error: {e}')

    _polling_task = asyncio.create_task(_run(), name='control_alerts_bot_polling')
