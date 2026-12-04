"""Отправка «Помощь клиенту» в Telegram (ручная и автоматическая)."""
from __future__ import annotations

from loguru import logger

from app_config import app_conf
from keyboards import build_connect_keyboard_markup
from tg_sender import send_telegram_media, send_telegram_message
from web_admin.core.help_config import (
    DEFAULT_HELP_PHOTO_ID,
    DEFAULT_HELP_TEXT,
    normalize_help_media_kind,
)


async def send_client_help_to_user(
    telegram_id: int,
    *,
    uuid: str | None = None,
) -> bool:
    """Отправляет инструкцию с кнопками «Подключение». True — успех."""
    sub_uuid = (uuid or '').strip() or None
    text = (app_conf.get('help_text', '') or '').strip() or DEFAULT_HELP_TEXT
    markup = await build_connect_keyboard_markup(sub_uuid)

    media_kind = normalize_help_media_kind(app_conf.get('help_media_kind', ''))
    file_id = (app_conf.get('help_photo_file_id', '') or '').strip()
    if not file_id and media_kind == 'photo':
        file_id = DEFAULT_HELP_PHOTO_ID

    try:
        if file_id:
            try:
                await send_telegram_media(
                    telegram_id, media_kind, file_id, caption=text, reply_markup=markup,
                )
            except Exception as media_err:
                logger.warning(
                    f"[CLIENT_HELP] send media ({media_kind}) failed for {telegram_id}: {media_err}; text fallback"
                )
                await send_telegram_message(
                    telegram_id, text, reply_markup=markup, disable_web_page_preview=True,
                )
        else:
            await send_telegram_message(
                telegram_id, text, reply_markup=markup, disable_web_page_preview=True,
            )
        return True
    except Exception as e:
        logger.error(f"[CLIENT_HELP] send failed for {telegram_id}: {e}")
        return False
