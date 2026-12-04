"""Конфигурация фичи «Помощь клиенту» (инструкция по подключению).

Настройки в таблице settings:
  help_photo_file_id — Telegram file_id медиа (фото / GIF / видео)
  help_photo_local   — относительный путь для превью в админке
  help_media_kind    — photo | animation | video
  help_text          — HTML-текст инструкции (подпись к медиа)

Кнопки под сообщением — те же «Подключение», что в главном меню бота
(см. keyboards.build_connect_keyboard_markup).
"""
from __future__ import annotations

HELP_MEDIA_KINDS = ('photo', 'animation', 'video')
DEFAULT_HELP_MEDIA_KIND = 'photo'
# animation: GIF отправляется как document (не send_animation) — без пережатия Telegram

# Фолбэк-фото (привязано к конкретному боту; при смене токена нужно перезалить).
DEFAULT_HELP_PHOTO_ID = (
    'REDACTED_SECRET_VALUE'
)

DEFAULT_HELP_TEXT = (
    "📱 <b>Как подключить VPN</b>\n\n"
    "<b>1.</b> Установите приложение <b>Happ</b> — выберите магазин ниже.\n"
    "<b>2.</b> Нажмите <b>«Добавить подписку в Happ»</b> — подписка добавится автоматически.\n\n"
    "Готово ✅ VPN заработает нажав кнопку подключиться."
)


def normalize_help_media_kind(raw: str | None) -> str:
    kind = (raw or DEFAULT_HELP_MEDIA_KIND).strip().lower()
    return kind if kind in HELP_MEDIA_KINDS else DEFAULT_HELP_MEDIA_KIND
