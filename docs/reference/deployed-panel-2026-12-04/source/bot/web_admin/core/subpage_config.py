"""Конфигурация Subpage, хранящаяся в таблице settings одним JSON.

Архитектура:
- Один ключ в settings: SETTING_KEY = 'subpage_config'.
- Внутри — блоки: main / links / headers / stubs / info.
- Веб-админка читает/пишет через load_config() и save_config().
- xuiweb endpoint /api/settings/info отдаёт ровно этот dict (см. xuiweb/run.py).
- Subpage при старте дёргает /api/settings/info и оверрайдит свои переменные.
  Если поле пустое или API не отвечает — Subpage падает на .env (фолбэк).

Все значения — простые JSON-типы (str / bool / int / list[str] / dict[str,str]).
Никаких чувствительных данных тут не должно быть (endpoint публичный).
"""
from __future__ import annotations

import json
import re
from typing import Any

from web_admin.async_db import async_query_db, async_execute_db


SETTING_KEY = 'subpage_config'
# Решение «использовать ли конфиг из админки» принимает сам subpage
# по флагу API_CUSTOM_SETTINGS в его .env. На уровне БД флага больше нет —
# xuiweb всегда отдаёт текущий конфиг.

# Темы страницы подписки. Совпадает с SUBSCRIPTION_PATH_THEMES в subpage,
# плюс отдельная «по умолчанию» (REDACTED_CONFIG_VALUE).
ALLOWED_THEMES: tuple[str, ...] = ('REDACTED_CONFIG_VALUE', 'REDACTED_CONFIG_VALUE_custom')

# Известные User-Agent VPN-приложений (подстроки, lowercase).
# Используем их как пресеты в multi-select; админ может добавить и свои.
APP_PROFILE_KEYS: tuple[str, ...] = ('happ', 'incy', 'v2raytun')

# Поля профиля подписки по приложению (HTTP-заголовки ответа subpage).
APP_PROFILE_FIELD_LABELS: dict[str, str] = {
    'profile_title': 'profile-title — название проекта',
    'support_url': 'support-url — поддержка',
    'profile_web_page_url': 'profile-web-page-url — сайт',
    'announce_url': 'announce-url — ссылка в анонсе',
    'announce': 'announce — текст объявления',
    'update_interval_hours': 'profile-update-interval — часы (1–24)',
}

# Какие поля показываем/отдаём для каждого клиента.
APP_PROFILE_UI: dict[str, dict[str, Any]] = {
    'happ': {
        'label': 'Happ',
        'icon': 'happ.png',
        'fields': (
            'profile_title', 'support_url', 'profile_web_page_url',
            'update_interval_hours', 'announce',
        ),
    },
    'incy': {
        'label': 'INCY',
        'icon': 'incy.png',
        'fields': (
            'profile_title', 'support_url', 'profile_web_page_url',
            'announce_url', 'update_interval_hours', 'announce',
        ),
    },
    'v2raytun': {
        'label': 'v2RayTun',
        'icon': 'v2.png',
        'fields': (
            'profile_title', 'support_url', 'announce_url',
            'update_interval_hours', 'announce',
        ),
    },
}

KNOWN_APP_USER_AGENTS: tuple[tuple[str, str], ...] = (
    ('happ',          'Happ'),
    ('incy',          'INCY'),
    ('clash',         'Clash / ClashX / Clash for Windows'),
    ('clash-meta',    'Clash Meta'),
    ('clash-verge',   'Clash Verge'),
    ('mihomo',        'mihomo'),
    ('titan',         'Titan'),
    ('tutnet',        'TutNet'),
    ('hiddify',       'Hiddify / Hiddify Next'),
    ('shadowrocket',  'Shadowrocket (iOS)'),
    ('shadowsocks',   'Shadowsocks'),
    ('sing-box',      'sing-box'),
    ('v2ray',         'V2Ray'),
    ('v2rayn',        'V2RayN (Windows)'),
    ('v2rayng',       'V2RayNG (Android)'),
    ('v2raytun',      'V2RayTun'),
    ('v2box',         'V2Box (iOS)'),
    ('nekoray',       'Nekoray'),
    ('nekobox',       'Nekobox'),
    ('streisand',     'Streisand'),
    ('foxray',        'FoxRay'),
)


def _default_app_profile() -> dict[str, Any]:
    return {
        'profile_title': '',
        'support_url': '',
        'profile_web_page_url': '',
        'announce_url': '',
        'announce': '',
        'update_interval_hours': 1,
    }


def _default_links() -> dict[str, str]:
    """Дефолты ссылок — те же, что зашиты в subpage/run.py."""
    return {
        'LINK_IOS':              'REDACTED_CONFIG_VALUE',
        'LINK_IOS_GLOBAL':       'REDACTED_CONFIG_VALUE',
        'LINK_ANDROID':          'REDACTED_CONFIG_VALUE',
        'LINK_ANDROID_APK':      'REDACTED_CONFIG_VALUE',
        'LINK_WINDOWS':          'REDACTED_CONFIG_VALUE',
        'LINK_MAC':              'REDACTED_CONFIG_VALUE',
        'LINK_LINUX':            'REDACTED_CONFIG_VALUE',
        'LINK_INCY_IOS':         'REDACTED_CONFIG_VALUE',
        'LINK_INCY_ANDROID':     'REDACTED_CONFIG_VALUE',
        'LINK_INCY_ANDROID_APK': 'REDACTED_CONFIG_VALUE',
        'LINK_INCY_WINDOWS':     'REDACTED_CONFIG_VALUE',
        'LINK_INCY_MAC':         'REDACTED_CONFIG_VALUE',
        'LINK_INCY_LINUX':       'REDACTED_CONFIG_VALUE',
    }


# Список ключей ссылок в каноническом порядке (используется и UI, и валидатором).
LINK_KEYS: tuple[str, ...] = tuple(_default_links().keys())


def default_config() -> dict[str, Any]:
    """Полный дефолтный конфиг. Используется при первом открытии админки."""
    return {
        'main': {
            'PROJECT_NAME':           '',
            'SUPPORT_URL':            '',
            'WEBSITE_URL':            '',
            'ANNOUNCE_TEXT':          '',
            'ENABLE_COPY_KEYS':       False,
            'UPDATE_INTERVAL_HOURS':  1,
            'SUBSCRIPTION_THEME':     'REDACTED_CONFIG_VALUE',
            'ALLOWED_APP_USER_AGENTS': [],
            'REQUIRE_HWID':           False,
            # Фильтр ссылок по меткам [PC]/[MOBILE]/[ROUTER]/[TV] в названии (fragment).
            # Subpage: только по X-Device-OS; без заголовка — все сервера (выкл по умолчанию).
            'PLATFORM_FILTER_ENABLED': False,
        },
        'apps': {
            key: _default_app_profile() for key in APP_PROFILE_KEYS
        },
        'links':   _default_links(),
        # Список пар {name, value} — допускает одинаковые имена с разными значениями.
        'headers': [],
        # Кастомные тексты заглушек. Логика разная:
        #   • HWID / UA   → отдаются subpage'ом одной base64-vless-строкой,
        #                   из списка выбирается СЛУЧАЙНАЯ фраза
        #                   (защита от детектирования по фиксированному тексту);
        #   • BLOCKED     → отдаётся xuiweb в JSON подписки (links: [...]),
        #                   ВСЕ фразы списка показываются как отдельные ссылки;
        #   • DEVICE_LIMIT → то же что BLOCKED, но для превышения HWID-лимита;
        #   • EXPIRED      → как DEVICE_LIMIT для истёкшей подписки, но только для HWID,
        #                   уже учтённых в лимите; новые сверх лимита получают DEVICE_LIMIT.
        #                   Каждый элемент — текст или готовая ссылка vless/vmess/… .
        'stubs': {
            'HWID':         [],
            'UA':           [],
            'BLOCKED':      [],
            'DEVICE_LIMIT': [],
            'HWID_BLOCKED': [],
            'DEVICE_TRASHED': [],
            'EXPIRED':      [],
        },
        'info': {
            'enabled': True,
            'sections': {
                'REDACTED_CONFIG_VALUE': True,
                'devices': True,
                'referral': True,
                'share': True,
                'renew': True,
                'faq': True,
            },
            'texts': {
                'page_title': 'О подписке',
                'share_hint': (
                    'Скопируйте ссылку и откройте её на другом устройстве — '
                    'там будет инструкция по подключению.'
                ),
                'renew_label_site': 'Продлить на сайте',
                'renew_label_tg': 'Продлить в Telegram',
                'devices_empty': 'Устройства появятся после первого подключения VPN-клиента.',
                'referral_hint': (
                    'Приглашайте друзей — получайте бесплатные дни подписки! '
                    'Отправьте ссылку ниже, бонусы начисляются автоматически.'
                ),
                'last_update_label': 'Обновлялась подписка',
            },
            'referral': {
                'link_bot': '',
                'link_site': '',
            },
            'renew': {
                'site_path': '/cabinet',
                'bot_url': '',
            },
            'faq_items': [],
        },
    }


# ─────────────────────────────────────────────────────────────────────────
# Загрузка / сохранение
# ─────────────────────────────────────────────────────────────────────────

async def load_config() -> dict[str, Any]:
    """Возвращает текущий конфиг, объединённый с дефолтами (на случай если
    в БД не хватает каких-то ключей после обновления приложения).
    """
    row = await async_query_db(
        "SELECT value FROM settings WHERE key = ?", (SETTING_KEY,), one=True,
    )
    raw: dict[str, Any] = {}
    if row and row.get('value'):
        try:
            parsed = json.loads(row['value'])
            if isinstance(parsed, dict):
                raw = parsed
        except (ValueError, TypeError):
            raw = {}
    return _merge_with_defaults(raw)


async def save_config(payload: dict[str, Any]) -> dict[str, Any]:
    """Валидирует пришедший конфиг, сохраняет одним JSON и возвращает финальный."""
    cfg = _validate(payload)
    serialized = json.dumps(cfg, ensure_ascii=False)
    # UPSERT в стиле SQLite (подставляем INSERT OR REPLACE через две операции).
    existing = await async_query_db(
        "SELECT 1 FROM settings WHERE key = ?", (SETTING_KEY,), one=True,
    )
    if existing:
        await async_execute_db(
            "UPDATE settings SET value = ? WHERE key = ?",
            (serialized, SETTING_KEY),
        )
    else:
        await async_execute_db(
            "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
            (
                SETTING_KEY, serialized,
                'JSON-конфиг страницы подписки (subpage), редактируется через /settings/subpage',
            ),
        )
    return cfg


# ─────────────────────────────────────────────────────────────────────────
# Внутренние утилиты
# ─────────────────────────────────────────────────────────────────────────

def _normalize_announce_text(raw: Any) -> str:
    return re.sub(r'[ \t]{2,}', ' ', str(raw or '').strip())[:200]


def _legacy_main_as_app_profile(main: dict[str, Any]) -> dict[str, Any]:
    """Миграция старых полей main → профиль приложения."""
    try:
        hours = int(main.get('UPDATE_INTERVAL_HOURS') or 1)
    except (TypeError, ValueError):
        hours = 1
    support = str(main.get('SUPPORT_URL') or '').strip()
    return {
        'profile_title': str(main.get('PROJECT_NAME') or '').strip(),
        'support_url': support,
        'profile_web_page_url': str(main.get('WEBSITE_URL') or '').strip(),
        'announce_url': support,
        'announce': _normalize_announce_text(main.get('ANNOUNCE_TEXT')),
        'update_interval_hours': max(1, min(hours, 24)),
    }


def _validate_app_profile(raw: Any) -> dict[str, Any]:
    prof = _default_app_profile()
    if not isinstance(raw, dict):
        return prof
    prof['profile_title'] = str(raw.get('profile_title') or '').strip()[:120]
    prof['support_url'] = str(raw.get('support_url') or '').strip()[:500]
    prof['profile_web_page_url'] = str(raw.get('profile_web_page_url') or '').strip()[:500]
    prof['announce_url'] = str(raw.get('announce_url') or '').strip()[:500]
    prof['announce'] = _normalize_announce_text(raw.get('announce'))
    try:
        hours = int(raw.get('update_interval_hours') or 1)
    except (TypeError, ValueError):
        hours = 1
    prof['update_interval_hours'] = max(1, min(hours, 24))
    return prof


def _validate_apps(raw: dict[str, Any], main_in: dict[str, Any]) -> dict[str, dict[str, Any]]:
    apps_in = raw.get('apps') if isinstance(raw.get('apps'), dict) else {}
    if apps_in:
        return {key: _validate_app_profile(apps_in.get(key)) for key in APP_PROFILE_KEYS}
    legacy = _legacy_main_as_app_profile(main_in if isinstance(main_in, dict) else {})
    return {key: dict(legacy) for key in APP_PROFILE_KEYS}


def _sync_main_from_happ(main: dict[str, Any], happ: dict[str, Any]) -> None:
    """Дублируем Happ-профиль в legacy-поля main для обратной совместимости."""
    main['PROJECT_NAME'] = happ.get('profile_title') or ''
    main['SUPPORT_URL'] = happ.get('support_url') or ''
    main['WEBSITE_URL'] = happ.get('profile_web_page_url') or ''
    main['ANNOUNCE_TEXT'] = happ.get('announce') or ''
    main['UPDATE_INTERVAL_HOURS'] = happ.get('update_interval_hours') or 1


def _merge_with_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    base = default_config()
    if not isinstance(raw, dict):
        return base
    for section in ('main', 'links', 'stubs', 'info'):
        v = raw.get(section)
        if isinstance(v, dict):
            if section == 'info':
                _merge_info_section(base['info'], v)
            else:
                base[section].update({k: v[k] for k in v if k in base[section]})
    if 'headers' in raw:
        base['headers'] = normalize_headers_list(raw.get('headers'))
    # Заглушки: должны быть list[str].
    for k in ('HWID', 'UA', 'BLOCKED', 'DEVICE_LIMIT', 'EXPIRED', 'HWID_BLOCKED', 'DEVICE_TRASHED'):
        v = raw.get('stubs', {}).get(k) if isinstance(raw.get('stubs'), dict) else None
        if isinstance(v, list):
            base['stubs'][k] = [str(x) for x in v if str(x).strip()]
    # ALLOWED_APP_USER_AGENTS: list[str].
    main_in = raw.get('main') if isinstance(raw.get('main'), dict) else {}
    if isinstance(main_in.get('ALLOWED_APP_USER_AGENTS'), list):
        base['main']['ALLOWED_APP_USER_AGENTS'] = [
            str(x).strip().lower() for x in main_in['ALLOWED_APP_USER_AGENTS'] if str(x).strip()
        ]
    apps_in = raw.get('apps') if isinstance(raw.get('apps'), dict) else {}
    if apps_in:
        for key in APP_PROFILE_KEYS:
            prof_in = apps_in.get(key)
            if isinstance(prof_in, dict):
                base['apps'][key].update({
                    k: prof_in[k] for k in prof_in if k in base['apps'][key]
                })
    elif main_in:
        legacy = _legacy_main_as_app_profile(main_in)
        base['apps'] = {key: dict(legacy) for key in APP_PROFILE_KEYS}
    _sync_main_from_happ(base['main'], base['apps']['happ'])
    theme = str(base['main'].get('SUBSCRIPTION_THEME') or 'REDACTED_CONFIG_VALUE').strip().lower()
    if theme == 'happcrypt' or theme not in ALLOWED_THEMES:
        base['main']['SUBSCRIPTION_THEME'] = 'REDACTED_CONFIG_VALUE'
    return base


_HEADER_NAME_RE = re.compile(r'^[A-Za-z0-9._-]+$')
_FAQ_ALLOWED_TAGS = frozenset(('p', 'b', 'strong', 'i', 'em', 'ul', 'ol', 'li', 'br', 'a'))
_FAQ_STRIP_RE = re.compile(r'<(script|style)[^>]*>.*?</\1>', re.IGNORECASE | re.DOTALL)


def _merge_info_section(base: dict[str, Any], incoming: dict[str, Any]) -> None:
    if isinstance(incoming.get('enabled'), bool):
        base['enabled'] = incoming['enabled']
    sec_in = incoming.get('sections')
    if isinstance(sec_in, dict):
        for k in base['sections']:
            if k in sec_in:
                base['sections'][k] = bool(sec_in[k])
    texts_in = incoming.get('texts')
    if isinstance(texts_in, dict):
        for k in base['texts']:
            if k in texts_in:
                base['texts'][k] = str(texts_in[k] or '')
    ref_in = incoming.get('referral')
    if isinstance(ref_in, dict):
        base['referral']['link_bot'] = str(
            ref_in.get('link_bot') or ref_in.get('link_bot_template') or base['referral']['link_bot']
        ).strip()
        base['referral']['link_site'] = str(
            ref_in.get('link_site') or ref_in.get('link_site_template') or base['referral']['link_site']
        ).strip()
    renew_in = incoming.get('renew')
    if isinstance(renew_in, dict):
        if 'site_path' in renew_in:
            base['renew']['site_path'] = str(renew_in.get('site_path') or base['renew']['site_path']).strip()
        base['renew']['bot_url'] = str(
            renew_in.get('bot_url') or renew_in.get('bot_url_template') or base['renew']['bot_url']
        ).strip()
    faq_in = incoming.get('faq_items')
    if isinstance(faq_in, list):
        base['faq_items'] = [_sanitize_faq_item(x) for x in faq_in if isinstance(x, dict)]


def _sanitize_faq_item(raw: dict[str, Any]) -> dict[str, Any]:
    item_id = str(raw.get('id') or '').strip() or f'faq-{abs(hash(str(raw))) % 10**8}'
    html_raw = str(raw.get('html') or '').strip()
    html_raw = _FAQ_STRIP_RE.sub('', html_raw)
    return {
        'id': item_id[:64],
        'enabled': bool(raw.get('enabled', True)),
        'title': str(raw.get('title') or '').strip()[:200],
        'heading': str(raw.get('heading') or '').strip()[:200],
        'image': str(raw.get('image') or '').strip()[:500],
        'html': html_raw[:8000],
    }


def _validate_info_section(info_in: dict[str, Any]) -> dict[str, Any]:
    base = default_config()['info']
    if not isinstance(info_in, dict):
        return base
    base['enabled'] = bool(info_in.get('enabled', True))
    sec_in = info_in.get('sections') if isinstance(info_in.get('sections'), dict) else {}
    for k in base['sections']:
        base['sections'][k] = bool(sec_in.get(k, base['sections'][k]))
    texts_in = info_in.get('texts') if isinstance(info_in.get('texts'), dict) else {}
    for k in base['texts']:
        base['texts'][k] = str(texts_in.get(k) or base['texts'][k]).strip()[:500]
    ref_in = info_in.get('referral') if isinstance(info_in.get('referral'), dict) else {}
    base['referral']['link_bot'] = str(
        ref_in.get('link_bot') or ref_in.get('link_bot_template') or base['referral']['link_bot']
    ).strip()[:500]
    base['referral']['link_site'] = str(
        ref_in.get('link_site') or ref_in.get('link_site_template') or base['referral']['link_site']
    ).strip()[:500]
    renew_in = info_in.get('renew') if isinstance(info_in.get('renew'), dict) else {}
    _site_renew = str(renew_in.get('site_path') or '/cabinet').strip()[:200]
    # Допускаем как полную ссылку (https://сайт/cabinet), так и относительный путь
    # (/cabinet — подставится к WEBSITE_URL). Слэш добавляем только для пути.
    if _site_renew and not _site_renew.startswith(('/', 'http://', 'https://')):
        _site_renew = '/' + _site_renew
    base['renew']['site_path'] = _site_renew
    base['renew']['bot_url'] = str(
        renew_in.get('bot_url') or renew_in.get('bot_url_template') or base['renew']['bot_url']
    ).strip()[:500]
    faq_in = info_in.get('faq_items')
    if isinstance(faq_in, list):
        base['faq_items'] = [_sanitize_faq_item(x) for x in faq_in if isinstance(x, dict)]
    return base


def normalize_header_name(name: str) -> str:
    """Нормализует имя HTTP-заголовка под формат, который subpage ждёт в .env:
    `_` → `-`, lowercase, обрезаем дефисы по краям.
    """
    cleaned = (name or '').strip().replace('_', '-').lower().strip('-')
    return cleaned


def normalize_headers_list(raw: Any) -> list[dict[str, str]]:
    """Приводит headers к списку {name, value}, сохраняя порядок и дубликаты имён.

    Поддерживает legacy-формат dict (имя → значение) и список dict / [name, value].
    """
    out: list[dict[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            name = ''
            value = ''
            if isinstance(item, dict):
                name = normalize_header_name(str(item.get('name') or item.get('k') or ''))
                value = str(item.get('value') if item.get('value') is not None else item.get('v') or '').strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                name = normalize_header_name(str(item[0]))
                value = str(item[1] or '').strip()
            else:
                continue
            if name and _HEADER_NAME_RE.match(name) and value:
                out.append({'name': name, 'value': value})
    elif isinstance(raw, dict):
        for raw_name, raw_value in raw.items():
            name = normalize_header_name(str(raw_name))
            value = str(raw_value or '').strip()
            if name and _HEADER_NAME_RE.match(name) and value:
                out.append({'name': name, 'value': value})
    return out


def _validate(raw: dict[str, Any]) -> dict[str, Any]:
    """Аккуратно типизирует и санитизирует входящий dict."""
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg

    main_in = raw.get('main') if isinstance(raw.get('main'), dict) else {}
    main = cfg['main']

    main['PROJECT_NAME']   = str(main_in.get('PROJECT_NAME')   or '').strip()
    main['SUPPORT_URL']    = str(main_in.get('SUPPORT_URL')    or '').strip()
    main['WEBSITE_URL']    = str(main_in.get('WEBSITE_URL')    or '').strip()
    # ANNOUNCE_TEXT (legacy): синхронизируется из apps.happ после валидации apps.
    announce_raw = str(main_in.get('ANNOUNCE_TEXT') or '').strip()
    announce_norm = re.sub(r'[ \t]{2,}', ' ', announce_raw)[:200]
    main['ANNOUNCE_TEXT']  = announce_norm

    main['ENABLE_COPY_KEYS'] = bool(main_in.get('ENABLE_COPY_KEYS'))
    main['REQUIRE_HWID']     = bool(main_in.get('REQUIRE_HWID'))
    main['PLATFORM_FILTER_ENABLED'] = bool(main_in.get('PLATFORM_FILTER_ENABLED'))

    try:
        hours = int(main_in.get('UPDATE_INTERVAL_HOURS') or 1)
    except (ValueError, TypeError):
        hours = 1
    main['UPDATE_INTERVAL_HOURS'] = max(1, min(hours, 24 * 7))

    theme = str(main_in.get('SUBSCRIPTION_THEME') or 'REDACTED_CONFIG_VALUE').strip().lower()
    if theme == 'happcrypt' or theme not in ALLOWED_THEMES:
        theme = 'REDACTED_CONFIG_VALUE'
    main['SUBSCRIPTION_THEME'] = theme

    ua_raw = main_in.get('ALLOWED_APP_USER_AGENTS') or []
    if isinstance(ua_raw, str):
        ua_raw = [p for p in ua_raw.split(',')]
    main['ALLOWED_APP_USER_AGENTS'] = sorted({
        s.strip().lower() for s in ua_raw if isinstance(s, (str, int)) and str(s).strip()
    })

    # Ссылки.
    links_in = raw.get('links') if isinstance(raw.get('links'), dict) else {}
    for k in LINK_KEYS:
        cfg['links'][k] = str(links_in.get(k) or '').strip()

    # Заголовки: список пар, дубликаты имён разрешены.
    cfg['headers'] = normalize_headers_list(raw.get('headers'))

    # Заглушки.
    stubs_in = raw.get('stubs') if isinstance(raw.get('stubs'), dict) else {}
    for k in ('HWID', 'UA', 'BLOCKED', 'DEVICE_LIMIT', 'EXPIRED', 'HWID_BLOCKED', 'DEVICE_TRASHED'):
        v = stubs_in.get(k) or []
        if isinstance(v, str):
            v = [v]
        cfg['stubs'][k] = [str(x).strip() for x in v if str(x).strip()]

    cfg['info'] = _validate_info_section(
        raw.get('info') if isinstance(raw.get('info'), dict) else {}
    )

    cfg['apps'] = _validate_apps(raw, main_in)
    _sync_main_from_happ(main, cfg['apps']['happ'])

    return cfg


__all__ = [
    'SETTING_KEY',
    'ALLOWED_THEMES',
    'APP_PROFILE_KEYS',
    'APP_PROFILE_UI',
    'APP_PROFILE_FIELD_LABELS',
    'KNOWN_APP_USER_AGENTS',
    'LINK_KEYS',
    'default_config',
    'load_config',
    'save_config',
    'normalize_header_name',
    'normalize_headers_list',
]
