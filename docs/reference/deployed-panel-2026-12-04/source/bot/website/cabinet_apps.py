"""VPN-приложения для раздела «Подключить» в веб-кабинете.

Хранятся в settings.website_cabinet_config → ключ ``apps`` (список).
"""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

# Встроенные приложения (всегда в конфиге, нельзя удалить).
BUILTIN_APP_IDS: tuple[str, ...] = ('happ', 'incy', 'clickhide')
# Обратная совместимость для импортов.
KNOWN_APP_IDS = BUILTIN_APP_IDS

MAX_APPS = 12
_APP_ID_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
_ICON_FILENAME_RE = re.compile(r'^[a-zA-Z0-9._-]+\.(svg|png|jpg|jpeg|webp|gif)$', re.IGNORECASE)

APP_LINK_FIELDS: tuple[tuple[str, str], ...] = (
    ('ios', 'iOS (App Store RU)'),
    ('ios_global', 'iOS (App Store Global)'),
    ('android', 'Android (Google Play)'),
    ('android_apk', 'Android (APK)'),
    ('windows', 'Windows'),
    ('mac', 'macOS'),
)

_DEEP_LINK_RE = re.compile(r'^[a-z][a-z0-9+.-]*://', re.IGNORECASE)


def _empty_links() -> dict[str, str]:
    return {key: '' for key, _ in APP_LINK_FIELDS}


def _default_links_happ() -> dict[str, str]:
    return {
        'ios': 'REDACTED_CONFIG_VALUE',
        'ios_global': 'REDACTED_CONFIG_VALUE',
        'android': 'REDACTED_CONFIG_VALUE',
        'android_apk': 'REDACTED_CONFIG_VALUE',
        'windows': 'REDACTED_CONFIG_VALUE',
        'mac': 'REDACTED_CONFIG_VALUE',
    }


def _default_links_incy() -> dict[str, str]:
    return {
        'ios': 'REDACTED_CONFIG_VALUE',
        'ios_global': '',
        'android': 'REDACTED_CONFIG_VALUE',
        'android_apk': 'REDACTED_CONFIG_VALUE',
        'windows': 'REDACTED_CONFIG_VALUE',
        'mac': 'REDACTED_CONFIG_VALUE',
    }


def default_apps() -> list[dict[str, Any]]:
    return [
        {
            'id': 'happ',
            'enabled': True,
            'sort': 0,
            'label': 'Happ',
            'icon': 'happ.svg',
            'deep_link': 'happ://add/',
            'notes': '',
            'links': _default_links_happ(),
        },
        {
            'id': 'incy',
            'enabled': True,
            'sort': 1,
            'label': 'INCY',
            'icon': 'incy.svg',
            'deep_link': 'incy://import/',
            'notes': '',
            'links': _default_links_incy(),
        },
        {
            'id': 'clickhide',
            'enabled': True,
            'sort': 2,
            'label': 'ClickHide',
            'icon': 'clickhide.png',
            'deep_link': 'clickhide://import?url=',
            'notes': 'Бета-тест',
            'links': {
                'android_apk': '/apps/clickhide/android',
                'windows': '/apps/clickhide/windows',
            },
        },
    ]


def normalize_app_id(raw: Any) -> str | None:
    app_id = str(raw or '').strip().lower()
    if not app_id or not _APP_ID_RE.match(app_id):
        return None
    return app_id


def is_builtin_app_id(app_id: str) -> bool:
    return app_id in BUILTIN_APP_IDS


def _default_app_by_id(app_id: str) -> dict[str, Any] | None:
    for app in default_apps():
        if app['id'] == app_id:
            return deepcopy(app)
    return None


def _normalize_icon(value: str, fallback: str) -> str:
    raw = (value or '').strip()
    if not raw:
        return fallback
    if raw.startswith(('http://', 'https://', '/')):
        return raw
    filename = raw.split('/')[-1].split('\\')[-1]
    if _ICON_FILENAME_RE.match(filename):
        return filename
    return fallback


def _normalize_deep_link(value: str, fallback: str) -> str:
    raw = (value or '').strip()
    if not raw:
        return fallback
    if not _DEEP_LINK_RE.match(raw):
        return fallback
    # brn-node://add?url=, clash://install-config?url= — не добавляем «/» в конец.
    if '?' in raw or raw.endswith('='):
        raw = re.sub(r'([?&]url=)/+$', r'\1', raw, flags=re.IGNORECASE)
        return raw
    if not raw.endswith('/'):
        raw += '/'
    return raw


def _normalize_links(raw: dict[str, Any] | None, fallback: dict[str, str]) -> dict[str, str]:
    src = raw if isinstance(raw, dict) else {}
    out: dict[str, str] = {}
    for key, _ in APP_LINK_FIELDS:
        if key in src:
            # Явно переданное значение (в т.ч. пустая строка) — не подставляем дефолт.
            out[key] = str(src.get(key) or '').strip()
        else:
            out[key] = str(fallback.get(key) or '').strip()
    return out


def _normalize_app(raw: dict[str, Any] | None, app_id: str) -> dict[str, Any]:
    base = _default_app_by_id(app_id) or {
        'id': app_id,
        'enabled': False,
        'sort': 99,
        'label': app_id,
        'icon': 'app.svg',
        'deep_link': '',
        'notes': '',
        'links': _empty_links(),
    }
    src = raw if isinstance(raw, dict) else {}
    enabled_raw = src.get('enabled')
    enabled = True
    if enabled_raw is False or enabled_raw == 0 or str(enabled_raw).strip().lower() in ('0', 'false', 'no'):
        enabled = False
    try:
        sort = int(src.get('sort', base['sort']))
    except (TypeError, ValueError):
        sort = int(base['sort'])
    label = str(src.get('label') or base['label']).strip() or base['label']
    icon = _normalize_icon(str(src.get('icon') or ''), str(base['icon']))
    deep_link = _normalize_deep_link(str(src.get('deep_link') or ''), str(base.get('deep_link') or ''))
    notes = str(src.get('notes') or '').strip()
    links = _normalize_links(src.get('links'), base.get('links') or {})
    return {
        'id': app_id,
        'enabled': enabled,
        'sort': sort,
        'label': label,
        'icon': icon,
        'deep_link': deep_link,
        'notes': notes,
        'links': links,
    }


def icon_public_url(icon: str, asset_version: str = '') -> str:
    raw = (icon or '').strip()
    if not raw:
        url = '/static/app.svg'
    elif raw.startswith(('http://', 'https://', '/')):
        url = raw
    else:
        url = f'/static/{raw.lstrip("/")}'
    if asset_version and url.startswith('/static/') and 'v=' not in url:
        return f'{url}?v={asset_version}'
    return url


def _reconcile_apps_sort(apps: list[dict[str, Any]]) -> None:
    """У включённых приложений sort = 0, 1, … без дубликатов."""
    enabled = [a for a in apps if a.get('enabled')]
    if not enabled:
        return
    if len(enabled) == 1:
        enabled[0]['sort'] = 0
        return
    enabled.sort(key=lambda a: (int(a.get('sort') or 0), str(a.get('id') or '')))
    for i, app in enumerate(enabled):
        app['sort'] = i


def _order_apps_list(apps: list[dict[str, Any]]) -> None:
    """In-place: включённые по sort, затем скрытые."""
    enabled = sorted(
        [a for a in apps if a.get('enabled')],
        key=lambda a: (int(a.get('sort') or 0), str(a.get('id') or '')),
    )
    disabled = sorted(
        [a for a in apps if not a.get('enabled')],
        key=lambda a: (int(a.get('sort') or 0), str(a.get('id') or '')),
    )
    apps[:] = enabled + disabled


def merge_apps(raw_apps: list[Any] | None) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    incoming_order: list[str] = []

    if isinstance(raw_apps, list):
        for item in raw_apps:
            if not isinstance(item, dict):
                continue
            app_id = normalize_app_id(item.get('id'))
            if not app_id:
                continue
            by_id[app_id] = _normalize_app(item, app_id)
            if app_id not in incoming_order:
                incoming_order.append(app_id)

    for app_id in BUILTIN_APP_IDS:
        if app_id not in by_id:
            by_id[app_id] = _normalize_app(None, app_id)

    order: list[str] = list(incoming_order)
    for app_id in BUILTIN_APP_IDS:
        if app_id not in order:
            order.append(app_id)
    for app_id in by_id:
        if app_id not in order:
            order.append(app_id)

    out = [by_id[app_id] for app_id in order][:MAX_APPS]

    _reconcile_apps_sort(out)
    _order_apps_list(out)
    return out


def validate_apps(raw_apps: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_apps, list):
        return default_apps()
    return merge_apps(raw_apps)


def apps_for_cabinet(apps: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Только включённые приложения, отсортированные по sort."""
    items = [a for a in (apps or []) if a.get('enabled')]
    items.sort(key=lambda a: (int(a.get('sort') or 0), str(a.get('id') or '')))
    return items


def enrich_app_for_template(app: dict[str, Any], asset_version: str = '') -> dict[str, Any]:
    links = app.get('links') or {}
    out = dict(app)
    out['has_ios'] = bool(links.get('ios') or links.get('ios_global'))
    out['has_android'] = bool(links.get('android') or links.get('android_apk'))
    out['has_pc'] = bool(links.get('windows') or links.get('mac'))
    out['icon_url'] = icon_public_url(str(app.get('icon') or ''), asset_version)
    return out


def cabinet_apps_for_template(apps: list[dict[str, Any]] | None, asset_version: str = '') -> list[dict[str, Any]]:
    return [enrich_app_for_template(a, asset_version) for a in apps_for_cabinet(merge_apps(apps))]


def legacy_apps_from_settings(settings: dict[str, str]) -> list[dict[str, Any]]:
    """Миграция из старых app_link_* (если в JSON ещё нет apps)."""
    apps = merge_apps(None)
    happ = next(a for a in apps if a['id'] == 'happ')
    mapping = {
        'ios': settings.get('app_link_ios', ''),
        'ios_global': settings.get('app_link_ios_global', ''),
        'android': settings.get('app_link_android', ''),
        'android_apk': settings.get('app_link_android_apk', ''),
        'windows': settings.get('app_link_windows', ''),
        'mac': settings.get('app_link_mac', ''),
    }
    for key, val in mapping.items():
        val = (val or '').strip()
        if val:
            happ['links'][key] = val
    return apps
