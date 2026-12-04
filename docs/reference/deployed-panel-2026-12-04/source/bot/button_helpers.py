"""Хелпер `btn()` для сборки InlineKeyboardButton с поддержкой
кастомных стилей (`style`) и кастомных эмодзи (`icon_custom_emoji_id`),
которые читаются из таблицы `settings` (ключи `<key>__style`, `<key>__icon`).

Если для кнопки нет записей — берутся дефолты из `button_registry.py`.

Поля `style` и `icon_custom_emoji_id` — это extra-поля Pydantic-модели
`InlineKeyboardButton` (aiogram 3 пропускает их через `extra="allow"`).
Они применяются Bot API сервером, который их понимает; стандартный сервер
безопасно их игнорирует.
"""

import re
from typing import Any, Optional

from aiogram.types import CopyTextButton, InlineKeyboardButton, WebAppInfo

from app_config import app_conf
from button_registry import (
    BUTTON_REGISTRY_MAP, ALLOWED_STYLES, ALLOWED_KINDS,
    style_meta_keys, kind_key, group_enabled_key, is_kind_aware,
    enabled_key, has_per_button_toggle,
)


# Telegram: текст inline-кнопки не длиннее 64 символов.
TG_BTN_TEXT_MAX = 64
_BTN_VAR_RE = re.compile(r'\{([a-zA-Z_][a-zA-Z0-9_]*)\}')


def format_btn_template(tpl: str, mapping: dict[str, Any] | None) -> str:
    """Подставляет `{name}` из mapping; неизвестные переменные оставляет как есть."""
    if not tpl:
        return ''
    if not mapping:
        return str(tpl)[:TG_BTN_TEXT_MAX]
    str_map = {str(k): '' if v is None else str(v) for k, v in mapping.items()}

    def _repl(m: re.Match) -> str:
        k = m.group(1)
        return str_map[k] if k in str_map else m.group(0)

    return _BTN_VAR_RE.sub(_repl, str(tpl))[:TG_BTN_TEXT_MAX]


def _resolve(key: str) -> tuple[str, str]:
    """Возвращает (style, icon) с учётом БД и дефолтов реестра.

    Пустые строки означают «не задано» — соответствующее поле не будет
    добавлено в InlineKeyboardButton.
    """
    reg = BUTTON_REGISTRY_MAP.get(key) or {}
    style_key, icon_key = style_meta_keys(key)
    # app_conf.get(default='') -> вернёт строку из settings, либо '' если нет.
    style = (app_conf.get(style_key, '') or '').strip().lower()
    icon = (app_conf.get(icon_key, '') or '').strip()
    if not style:
        style = (reg.get('default_style') or '').strip().lower()
    if not icon:
        icon = (reg.get('default_icon') or '').strip()
    if style not in ALLOWED_STYLES:
        style = ''
    return style, icon


def btn(
    key: str,
    *,
    text: Optional[str] = None,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    web_app: Any = None,
    login_url: Any = None,
    switch_inline_query: Optional[str] = None,
    switch_inline_query_current_chat: Optional[str] = None,
    pay: Optional[bool] = None,
    copy_text: Any = None,
    style: Optional[str] = None,
    icon_custom_emoji_id: Optional[str] = None,
    text_vars: Optional[dict[str, Any]] = None,
) -> InlineKeyboardButton:
    """Собирает InlineKeyboardButton по реестру + override-параметрам.

    Поведение:
    - `text` — если передан, перебивает значение из настроек.
      Иначе берётся `app_conf.get(key, default_text)` из реестра.
    - `text_vars` — словарь для шаблона (`{name}`, `{price}`, …). Если задан,
      подставляется в итоговый текст.
    - `style`, `icon_custom_emoji_id` — если переданы явно, используются как есть
      (override). Иначе подтягиваются из настроек (`<key>__style`, `<key>__icon`)
      или из дефолтов реестра.

    Все необязательные kwargs (callback_data/url/web_app/...) прокидываются
    в InlineKeyboardButton без изменений.
    """
    reg = BUTTON_REGISTRY_MAP.get(key) or {}
    if text is None:
        text = app_conf.get(key, reg.get('default_text', key))
    if text_vars:
        text = format_btn_template(str(text or ''), text_vars)

    if style is None or icon_custom_emoji_id is None:
        resolved_style, resolved_icon = _resolve(key)
        if style is None:
            style = resolved_style
        if icon_custom_emoji_id is None:
            icon_custom_emoji_id = resolved_icon

    # Telegram требует непустой text. Иконка рисуется перед ним, а не вместо.
    # Пустая подпись при заданной кастомной иконке — один пробел, виден только эмодзи.
    if not str(text or '').strip():
        text = ' ' if icon_custom_emoji_id else str(reg.get('default_text') or key)
    text = str(text)[:TG_BTN_TEXT_MAX]

    kwargs: dict[str, Any] = {'text': text}
    if callback_data is not None:
        kwargs['callback_data'] = callback_data
    if url is not None:
        kwargs['url'] = url
    if web_app is not None:
        kwargs['web_app'] = web_app
    if login_url is not None:
        kwargs['login_url'] = login_url
    if switch_inline_query is not None:
        kwargs['switch_inline_query'] = switch_inline_query
    if switch_inline_query_current_chat is not None:
        kwargs['switch_inline_query_current_chat'] = switch_inline_query_current_chat
    if pay is not None:
        kwargs['pay'] = pay
    if copy_text is not None:
        kwargs['copy_text'] = (
            copy_text if isinstance(copy_text, CopyTextButton)
            else CopyTextButton(text=str(copy_text))
        )
    if style:
        kwargs['style'] = style
    if icon_custom_emoji_id:
        kwargs['icon_custom_emoji_id'] = icon_custom_emoji_id

    return InlineKeyboardButton(**kwargs)


def connect_btn(
    key: str,
    *,
    target_url: str,
    respect_group_toggle: bool = True,
    text: Optional[str] = None,
):
    """Сборщик кнопки группы «Подключение» (kind-aware).

    Учитывает режим открытия (`<key>__kind`: url|webapp), берёт стиль и иконку
    из настроек (как `btn()`), а также видимость кнопки.

    - `target_url` — целевая ссылка (используется и для url, и для webapp).
    - `respect_group_toggle=True` — если у группы есть тумблер
      (`group_<gid>_enabled`) и он выключен **или** у кнопки есть персональный
      тумблер (`<key>__enabled`) и он выключен, возвращает None.
      Для нотификаций (например, после revoke), где кнопка обязательна,
      передавайте `respect_group_toggle=False` — в этом случае оба тумблера
      игнорируются.
    - `text` — если передан, перебивает текст из настроек.

    Возвращает InlineKeyboardButton, либо None если кнопка скрыта.
    """
    if not is_kind_aware(key):
        # Для kind-неаффинных кнопок просто отдаём обычный btn() с url'ом
        return btn(key, url=target_url, text=text)

    reg = BUTTON_REGISTRY_MAP.get(key) or {}

    if respect_group_toggle:
        # Персональный тумблер видимости конкретной кнопки.
        if has_per_button_toggle(key):
            if str(app_conf.get(enabled_key(key), '1')) == '0':
                return None
        # Тумблер всей группы.
        gid = reg.get('group') or ''
        gk = group_enabled_key(gid)
        if gk and str(app_conf.get(gk, '1')) == '0':
            return None

    default_kind = (reg.get('default_kind') or 'url').lower()
    kind = (app_conf.get(kind_key(key), default_kind) or default_kind).strip().lower()
    if kind not in ALLOWED_KINDS:
        kind = default_kind

    if kind == 'webapp':
        return btn(key, web_app=WebAppInfo(url=target_url), text=text)
    return btn(key, url=target_url, text=text)


def page_nav_row(
    prev_callback: Optional[str] = None,
    next_callback: Optional[str] = None,
) -> list:
    """Ряд стрелок листания (`btn_page_prev` / `btn_page_next`). Пустые стороны пропускаются."""
    row = []
    if prev_callback:
        row.append(btn('btn_page_prev', callback_data=prev_callback))
    if next_callback:
        row.append(btn('btn_page_next', callback_data=next_callback))
    return row


__all__ = ['btn', 'connect_btn', 'format_btn_template', 'page_nav_row', 'TG_BTN_TEXT_MAX']
