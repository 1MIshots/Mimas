from quart import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app, session, Response
import json
import asyncio
import logging
import re
from datetime import datetime, timedelta
import pytz
import os
import base64
import httpx

from app_config import app_conf
from config import SETTING_ENV_LOCKED_KEYS
from web_admin.core.backup_job import (
    is_manual_backup_running,
    start_manual_backup_background,
)
from web_admin.core.remnawave_panel_backup import inspect_local_panel
from src.telegram_html import is_html_text_setting_key, validate_telegram_html
import uuid
from functools import wraps

logger = logging.getLogger(__name__)

# Экспорт/импорт стилей кнопок: только ключи из button_registry, SQL всегда
# с плейсхолдерами. Чужие settings (токены, платежи) в файл не попадают и
# из файла не пишутся.
_BUTTONS_EXPORT_FORMAT = 'rmonly.buttons'
_BUTTONS_EXPORT_FORMAT_LEGACY = 'remnamodese.buttons'
_BUTTONS_EXPORT_VERSION = 1
_BUTTONS_IMPORT_MAX_BYTES = 256 * 1024
_BUTTONS_TEXT_MAX = 96
_BUTTONS_ICON_MAX = 32
_BUTTONS_UPSERT_SQL = (
    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
)
_BTN_KEY_RE = re.compile(r'^btn_[a-z0-9_]+$')

# Импортируем login_required из run.py
# Декоратор будет доступен через замыкание при вызове attach_settings_routes

# Глобальный словарь для хранения статуса задач добавления клиентов
# Формат: {server_id: {'status': 'running'|'completed'|'error', 'progress': 0-100, 'current': 0, 'total': 0, 'added': 0, 'failed': 0, 'message': ''}}
_location_add_tasks = {}


def _dns_index_ui() -> dict:
    try:
        from web_admin.core import dns_index
        return {**dns_index.status(), 'providers': dns_index.providers()}
    except Exception:
        return {'providers': {}, 'error': None, 'ips': 0, 'records': 0, 'updated_at': None, 'running': False}


def _devices_db_path() -> str | None:
    """Путь к devices.db. None, если модуль не установлен / БД не найдена.

    Берём DEVICES_DB_PATH из devices.config, а не хардкодим путь — так бэкап
    останется в ладу с возможным переносом модуля.
    """
    try:
        from devices.config import DEVICES_DB_PATH  # lazy import: devices не везде есть
        return os.path.abspath(DEVICES_DB_PATH)
    except Exception:
        return None


def _button_settings_key_list() -> list[str]:
    """Ключи settings, относящиеся только к стилю/текстам кнопок."""
    from button_registry import (
        BUTTON_REGISTRY, GROUP_TOGGLE_KEYS,
        style_meta_keys, kind_key, is_kind_aware,
        enabled_key, has_per_button_toggle,
        MAIN_MENU_LAYOUT_SETTING,
    )
    keys: list[str] = []
    for b in BUTTON_REGISTRY:
        key = b['key']
        keys.append(key)
        sk, ik = style_meta_keys(key)
        keys.extend([sk, ik])
        if is_kind_aware(key):
            keys.append(kind_key(key))
        if has_per_button_toggle(key):
            keys.append(enabled_key(key))
    keys.extend(GROUP_TOGGLE_KEYS.values())
    keys.append(MAIN_MENU_LAYOUT_SETTING)
    return keys


async def _upsert_button_setting(key: str, value: str, description: str) -> None:
    """Параметризованный UPSERT. `key` задаёт только allowlist вызывающего кода."""
    from web_admin.async_db import async_execute_db
    await async_execute_db(_BUTTONS_UPSERT_SQL, (key, value, description))


async def _reload_buttons_cache() -> None:
    try:
        await app_conf.load_settings()
    except Exception as e:
        current_app.logger.warning(f"[BUTTONS] reload settings: {e}")
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post('REDACTED_CONFIG_VALUE/api/reload-settings')
    except Exception:
        pass


# Секреты касс: в HTML не отдаём. Пустое поле при сохранении не стирает значение.
PAYMENT_SECRET_KEYS = frozenset({
    'yookassa_secret_key',
    'cryptobot_token',
    'yoomoney_token',
    'yoomoney_notification_secret',
    'platega_api_secret',
    'paydex_secret_key',
    'paydex_webhook_secret',
    'REDACTED_CONFIG_VALUE',
    'REDACTED_CONFIG_VALUE',
})


# Глобальный словарь для хранения статуса задач синхронизации
# Формат: {server_id: SyncResult}
_sync_tasks = {}


async def reload_bot_settings():
    """Отправляет локальный запрос боту для перезагрузки настроек."""
    bot_api_url = 'REDACTED_CONFIG_VALUE/api/reload-settings'
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.post(bot_api_url)
            resp.raise_for_status()
            current_app.logger.info(f"Настройки бота успешно перезагружены через API: {resp.json()}")
    except httpx.HTTPStatusError as e:
        current_app.logger.error(f"Ошибка HTTP при перезагрузке настроек бота: {e.response.status_code} - {e.response.text}")
    except httpx.RequestError as e:
        current_app.logger.error(f"Ошибка запроса при перезагрузке настроек бота: {e}")
    except Exception as e:
        current_app.logger.error(f"Неизвестная ошибка при перезагрузке настроек бота: {e}")


def attach_settings_routes(admin_bp_instance, query_db_func, execute_db_func):
    logger.info("[SETTINGS_ROUTES] Регистрация маршрутов для settings (Remnawave-only)")
    
    @admin_bp_instance.route('/settings/general', methods=['GET', 'POST'])
    async def settings_general():
        # Импортируем асинхронные обертки
        from web_admin.async_db import async_execute_db, async_query_db
        
        if request.method == 'POST':
            form = await request.form
            toggle_button_keys = ['show_payment_yookassa', 'show_payment_tgstar', 'show_payment_cryptobot',
                                 'show_payment_yoomoney', 'show_payment_promo_code', 'show_payment_manual',
                                 'show_payment_platega', 'show_payment_paydex', 'show_payment_wata', 'show_payment_wata2', 'show_partner_program_button',
                                 'referral_program_enabled',
                                 'yookassa_sbp_only', 'remnawave_show_traffic_stub',
                                 'bot_rate_limit_enabled', 'bot_maintenance_enabled', 'show_website_button', 'admin_ip_whitelist_enabled',
                                 'alkatras_enabled', 'return_discount_enabled',
                                 'devices_delete_requires_payment',
                                 'restore_clients_enabled',
                                 'host_load_enabled',
                                 'happ_ios_hwid_rebind_enabled',
                                 'dns_index_enabled',
                                 'payment_app_only_enabled']
            
            # Обработка метода защиты при регистрации (select вместо чекбоксов)
            current_app.logger.info(f"[SETTINGS] Форма содержит ключи: {list(form.keys())}")
            if 'registration_protection_method' in form:
                protection_method = form.get('registration_protection_method', '').strip()
                current_app.logger.info(f"[SETTINGS] Сохранение метода защиты: '{protection_method}'")
                
                if protection_method:
                    # Проверяем существование записей и создаем их, если нужно
                    bot_protection_exists = await async_query_db("SELECT 1 FROM settings WHERE key = 'bot_protection_enabled'", (), one=True)
                    channel_subscription_exists = await async_query_db("SELECT 1 FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_enabled'", (), one=True)
                    
                    if not bot_protection_exists:
                        await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", 
                                              ('bot_protection_enabled', '0', 'Включить защиту от ботов при регистрации (0/1)'))
                    if not channel_subscription_exists:
                        await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", 
                                              ('channel_REDACTED_CONFIG_VALUE_enabled', '0', 'Включить обязательную подписку на канал при регистрации (0/1)'))
                    
                    # Сначала отключаем оба метода, потом включаем нужный
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('0', 'bot_protection_enabled'))
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('0', 'channel_REDACTED_CONFIG_VALUE_enabled'))
                    
                    if protection_method == 'bot_protection':
                        await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('1', 'bot_protection_enabled'))
                        current_app.logger.info("[SETTINGS] Установлена защита от ботов")
                    elif protection_method == 'channel_REDACTED_CONFIG_VALUE':
                        await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('1', 'channel_REDACTED_CONFIG_VALUE_enabled'))
                        current_app.logger.info("[SETTINGS] Установлена подписка на канал")
                    elif protection_method == 'none':
                        current_app.logger.info("[SETTINGS] Защита отключена")
                    
                    # Проверяем результат
                    bot_check = await async_query_db("SELECT value FROM settings WHERE key = 'bot_protection_enabled'", (), one=True)
                    channel_check = await async_query_db("SELECT value FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_enabled'", (), one=True)
                    current_app.logger.info(f"[SETTINGS] После сохранения: bot_protection={bot_check['value'] if bot_check else 'N/A'}, channel_REDACTED_CONFIG_VALUE={channel_check['value'] if channel_check else 'N/A'}")
                else:
                    current_app.logger.warning("[SETTINGS] Значение 'registration_protection_method' пустое!")
            else:
                current_app.logger.warning("[SETTINGS] Ключ 'registration_protection_method' не найден в форме!")

            # Обработка настроек модератора (только для админа)
            if session.get('admin_role') == 'admin':
                import json as _json
                mod_pwd = form.get('moderator_web_password', '').strip()
                mod_sections = [k.replace('moderator_section_', '') for k in form.keys() if k.startswith('moderator_section_')]
                # Пароль: обновляем только если введён (пустое поле = не менять)
                if 'moderator_web_password' in form:
                    await async_execute_db(
                        "INSERT OR REPLACE INTO settings (key, value, description) VALUES (?, ?, ?)",
                        ('moderator_web_password', mod_pwd, 'Пароль для входа модератора в веб-админку')
                    )
                await async_execute_db(
                    "INSERT OR REPLACE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('moderator_sections', _json.dumps(mod_sections), 'Разделы, видимые модератору (JSON)')
                )

            # ── Валидация admin_ip_whitelist + anti-lockout ──────────────────
            # Если пользователь хочет включить whitelist, но его текущий IP не
            # входит в список — отказываем (иначе он сам себя отрежет от админки).
            try:
                from web_admin.core.ip_whitelist import (
                    parse_cidr_list, resolve_client_ip,
                    is_ip_allowed, is_loopback,
                )
                _wl_raw = (form.get('admin_ip_whitelist') or '').strip()
                _wl_enabled_form = ('admin_ip_whitelist_enabled' in form)
                _wl_nets, _wl_errors = parse_cidr_list(_wl_raw)
                if _wl_errors:
                    await flash(
                        'IP whitelist: некорректные значения, исправьте: '
                        + ', '.join(_wl_errors[:5]),
                        'danger',
                    )
                    return redirect(url_for('admin.settings_general'))
                if _wl_enabled_form:
                    _client_ip = resolve_client_ip(request)
                    if (not is_loopback(_client_ip)) and (not is_ip_allowed(_client_ip, _wl_nets)):
                        await flash(
                            'IP whitelist не включён: ваш текущий IP '
                            f'{_client_ip} не входит в список. Добавьте его в правила, '
                            'затем включите тумблер.',
                            'danger',
                        )
                        return redirect(url_for('admin.settings_general'))
            except Exception as _wl_save_e:
                current_app.logger.warning(f"[WHITELIST] save validation error: {_wl_save_e}")

            for key, value in form.items():
                # Приманки автозаполнения из формы основных настроек (не ключи settings)
                if key.startswith('gen_honey_'):
                    continue
                if key in SETTING_ENV_LOCKED_KEYS:
                    continue
                if key in ('telegram_proxy_url', 'yookassa_proxy_url', 'platega_proxy_url'):
                    value = (value or '').strip()
                if key == 'platega_api_url':
                    raw_url = (value or '').strip()
                    if raw_url:
                        from src.pay.platega import normalize_platega_api_base
                        norm_url = normalize_platega_api_base(raw_url)
                        if not norm_url:
                            await flash(
                                'Platega: некорректный адрес API — нужен http(s)://домен[/путь]. Поле не сохранено.',
                                'danger',
                            )
                            continue
                        raw_url = norm_url
                    value = raw_url
                # admin_ip_whitelist — нормализуем перед сохранением.
                if key == 'admin_ip_whitelist':
                    value = (value or '').replace(';', ',').replace('\n', ',')
                    parts = [p.strip() for p in value.split(',') if p and p.strip()]
                    value = ', '.join(parts)
                # Пропускаем скрытые поля защиты - они обрабатываются отдельно выше
                if key in ['bot_protection_enabled', 'channel_REDACTED_CONFIG_VALUE_enabled', 'registration_protection_method']:
                    continue
                # Пропускаем настройки модератора — обработаны выше
                if key == 'moderator_web_password' or key.startswith('moderator_section_'):
                    continue
                # Legacy: больше не редактируется в UI
                if key == 'REDACTED_CONFIG_VALUE_provider':
                    continue
                if key == 'referral_limit_per_day':
                    continue
                if key == 'xuiweb_rw_hwid_sync_enabled':
                    continue
                # Заполняются при запуске бота, в UI только просмотр
                if key in ('bot_url_page', 'site_url_page'):
                    continue
                # Ключ сессий не редактируется: только отдельный сброс
                if key == 'web_admin_secret_key':
                    continue
                if key in (
                    'cleanup_disabled_clients_enabled',
                    'server_health_check_enabled',
                    'server_health_check_interval_minutes',
                ) or key.startswith('cleanup_'):
                    continue
                if key not in toggle_button_keys:
                    if key in PAYMENT_SECRET_KEYS:
                        value = (value or '').strip()
                        if not value:
                            continue

                    # При изменении пароля админа сбрасываем секретный ключ сессий
                    if key == 'admin_web_password':
                        # Получаем старое значение пароля
                        old_password_row = await async_query_db("SELECT value FROM settings WHERE key = ?", (key,))
                        old_password = old_password_row[0]['value'] if old_password_row and old_password_row[0] else None
                        
                        # Если пароль изменился, генерируем новый секретный ключ
                        if old_password != value:
                            new_secret_key = os.urandom(32)
                            secret_key_b64 = base64.b64encode(new_secret_key).decode('utf-8')
                            await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (secret_key_b64, 'web_admin_secret_key'))
                            # Ключ читается из БД только при импорте web_admin.run, поэтому
                            # подменяем его и в живом процессе — иначе куки, подписанные
                            # старым ключом, останутся валидными до рестарта админки.
                            # Текущая сессия переподпишется новым ключом в этом же ответе,
                            # все остальные станут недействительными сразу.
                            current_app.config['SECRET_KEY'] = new_secret_key
                            current_app.logger.info("[SETTINGS] Пароль админа изменен, секретный ключ сессий сброшен")
                    
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))

            for key in toggle_button_keys:
                if key in form:
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('1', key))
                else:
                    await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('0', key))

            # Перезагружаем кэш настроек после сохранения
            try:
                await app_conf.load_settings()
            except Exception as e:
                current_app.logger.error(f"Ошибка перезагрузки кэша настроек: {e}")

            try:
                from web_admin.core.notify_bot import restart_notify_bot
                await restart_notify_bot()
            except Exception as _nb_e:
                current_app.logger.warning(f"[NOTIFY-BOT] рестарт после сохранения настроек: {_nb_e}")

            try:
                from web_admin.core.dns_index import sync_scheduler as _dns_index_sync
                await _dns_index_sync()
            except Exception as _di_e:
                current_app.logger.warning(f"[DNS-INDEX] после сохранения настроек: {_di_e}")

            # Сбрасываем кэш IP-whitelist, чтобы изменения применились мгновенно
            try:
                from web_admin.core.ip_whitelist import invalidate_cache as _wl_invalidate
                _wl_invalidate()
            except Exception:
                pass

            # Проверяем сохраненные значения защиты после всех операций
            if 'registration_protection_method' in form:
                bot_check_final = await async_query_db("SELECT value FROM settings WHERE key = 'bot_protection_enabled'", (), one=True)
                channel_check_final = await async_query_db("SELECT value FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_enabled'", (), one=True)
                current_app.logger.info(f"[SETTINGS] Финальная проверка после сохранения: bot_protection={bot_check_final['value'] if bot_check_final else 'N/A'}, channel_REDACTED_CONFIG_VALUE={channel_check_final['value'] if channel_check_final else 'N/A'}")
            
            # Отправляем команду боту на перезагрузку настроек (только локально)
            try:
                bot_api_url = 'REDACTED_CONFIG_VALUE/api/reload-settings'
                async with httpx.AsyncClient(timeout=5.0) as client:
                    response = await client.post(bot_api_url)
                    if response.status_code == 200:
                        current_app.logger.info("Настройки бота успешно перезагружены через API")
                    else:
                        current_app.logger.warning(f"Не удалось перезагрузить настройки бота: HTTP {response.status_code}")
            except Exception as e:
                current_app.logger.warning(f"Ошибка при вызове API перезагрузки настроек бота: {e}")

            await flash('Основные настройки успешно обновлены!', 'success')
            r = redirect(url_for('admin.settings_general') + '#saved')
            r.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            return r

        settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")

        try:
            exists = await async_query_db("SELECT 1 FROM settings WHERE key = 'trial_limit_ip'", (), one=True)
            if not exists:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('trial_limit_ip', '1', 'Лимит устройств при пробном периоде (0 = без лимита)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            exists_proxy = await async_query_db("SELECT 1 FROM settings WHERE key = 'telegram_proxy_url'", (), one=True)
            if not exists_proxy:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'telegram_proxy_url',
                        '',
                        'Прокси для исходящих запросов бота и админки к api.telegram.org (HTTP/HTTPS/SOCKS). Пример: socks5://REDACTED_CONFIG_VALUE:1080 или http://REDACTED@host:8080. Пусто — без прокси.',
                    ),
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # default_REDACTED_CONFIG_VALUE_mode убран - все пользователи создаются на всех серверах

        # Автоинициализация ссылки на канал бота (для динамической кнопки "Наш канал")
        try:
            exists_channel = await async_query_db("SELECT 1 FROM settings WHERE key = 'bot_channel_link'", (), one=True)
            if not exists_channel:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('bot_channel_link', '', 'Ссылка на канал бота (показывает кнопку \"Наш канал\" в главном меню). Текст кнопки редактируется ниже.')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        
        # Автоинициализация настроек модератора
        try:
            for mkey, mval, mdesc in [
                ('moderator_web_password', '', 'Пароль для входа модератора в веб-админку'),
                ('moderator_sections', '["dashboard","users","payments"]', 'Разделы, видимые модератору (JSON)'),
            ]:
                exists_m = await async_query_db("SELECT 1 FROM settings WHERE key = ?", (mkey,), one=True)
                if not exists_m:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (mkey, mval, mdesc)
                    )
        except Exception:
            pass

        # Автоинициализация кастомного URL (для динамической кнопки "КастомURL")
        try:
            exists_custom_url = await async_query_db("SELECT 1 FROM settings WHERE key = 'bot_custom_url'", (), one=True)
            if not exists_custom_url:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('bot_custom_url', '', 'Кастомный URL (показывает кнопку \"КастомURL\" в главном меню). Текст кнопки редактируется ниже.')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автодобавление недостающих ключей для методов оплаты (включая Platega)
        try:
            ensure = [
                ('show_payment_manual', '0', 'Показывать метод оплаты Переводом (0/1)'),
                ('manual_transfer_link_30', '', 'Ссылка для оплаты перевода на 30 дней'),
                ('manual_transfer_link_60', '', 'Ссылка для оплаты перевода на 60 дней'),
                ('manual_transfer_link_90', '', 'Ссылка для оплаты перевода на 90 дней'),
                ('show_payment_platega', '0', 'Показывать метод оплаты Platega (СБП/QR)'),
                ('platega_merchant_id', '', 'Platega: MerchantId'),
                ('platega_api_secret', '', 'Platega: API Secret'),
                ('show_payment_paydex', '0', 'Показывать метод оплаты Paydex (СБП/карты)'),
                ('paydex_secret_key', '', 'Paydex: секретный ключ проекта (sk_live_ или sk_test_)'),
                ('paydex_webhook_secret', '', 'Paydex: webhook_secret из раздела API-ключи (не секретный ключ)'),
                ('show_payment_wata', '0', 'Показывать метод оплаты Wata (карты / СБП по терминалу токена)'),
                ('REDACTED_CONFIG_VALUE', '', 'Wata: Access Token (Bearer JWT из ЛК терминала; см. ENV REDACTED_CONFIG_VALUE)'),
                ('wata_terminal_public_id', '', 'Wata: Terminal Public ID (UUID терминала; виджет, см. ENV WATA_TERMINAL_PUBLIC_ID)'),
                ('show_payment_wata2', '0', 'Показывать метод оплаты Wata 2 (второй терминал, те же тарифы что у Wata)'),
                ('REDACTED_CONFIG_VALUE', '', 'Wata 2: Access Token второго терминала (Bearer JWT; см. ENV REDACTED_CONFIG_VALUE)'),
                ('wata2_terminal_public_id', '', 'Wata 2: Terminal Public ID второго терминала (см. ENV WATA2_TERMINAL_PUBLIC_ID)'),
                ('platega_enabled_methods', '[2]', '⚠️ DEPRECATED: больше не используется. С переходом на Platega v2 endpoint метод оплаты выбирает плательщик на странице Platega. Настройка оставлена для обратной совместимости и будет удалена в будущих версиях.'),
                ('btn_partner_program', '🤝 Партнёрская программа', 'Текст кнопки Партнёрская программа'),
                ('show_partner_program_button', '1', 'Показывать кнопку Партнёрская программа (0/1)'),
                ('referral_program_enabled', '1', 'Реферальная программа в боте и на сайте. Выключено — кнопка скрыта.'),

                ('web_user_agreement_link', '', 'Ссылка на Пользовательское соглашение (кнопка в О сервисе). Текст кнопки редактируется ниже.'),
                ('web_privacy_policy_link', '', 'Ссылка на Политику конфиденциальности (кнопка в О сервисе). Текст кнопки редактируется ниже.'),
                ('support_link', '', 'Ссылка на поддержку. Текст кнопки редактируется ниже.'),
                ('support_custom_link', '', 'Кастомная ссылка поддержки (отображается над основной кнопкой поддержки). Текст кнопки редактируется ниже.'),
                ('btn_support_link', '💬 Перейти в поддержку', 'Текст кнопки перехода в поддержку (для ссылки выше)'),
                ('btn_support_custom_link', '📞 Кастомная поддержка', 'Текст кнопки кастомной ссылки поддержки (для ссылки выше)'),
                ('sub_page_url', '', 'URL страницы подписки (для формирования ссылок на подписку).'),
                ('sub_page_url2', '', 'Альтернативный URL страницы подписки: при заполнении в боте появляется кнопка «Подключиться 2».'),
                ('REDACTED_CONFIG_VALUE', '',
                 'Токен отдельного бота уведомлений (не основной VPN-бот). В @BotFather включите Threaded Mode.'),
            ]
            existing_keys_all = [r['key'] for r in settings_rows]
            for k, v, d in ensure:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # перечитать после возможных вставок
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Legacy: web_2ip_token — удалён, GeoIP через ip66.mmdb в корне проекта
        try:
            await async_execute_db("DELETE FROM settings WHERE key = 'web_2ip_token'")
        except Exception:
            pass

        # Автоинициализация настройки YooKassa: только СБП
        try:
            exists_sbp = await async_query_db("SELECT 1 FROM settings WHERE key = 'yookassa_sbp_only'", (), one=True)
            if not exists_sbp:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('yookassa_sbp_only', '0', 'YooKassa: принимать только СБП (выкл/вкл)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            exists_yk_proxy = await async_query_db("SELECT 1 FROM settings WHERE key = 'yookassa_proxy_url'", (), one=True)
            if not exists_yk_proxy:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'yookassa_proxy_url',
                        '',
                        'Прокси для исходящих запросов к API ЮKassa (HTTP/HTTPS/SOCKS). Пример: http://REDACTED@host:8080 или socks5://REDACTED_CONFIG_VALUE:1080. Пусто — напрямую. Резерв: YOOKASSA_PROXY_URL.',
                    ),
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            _pao_seed = (
                ('payment_app_only_enabled', '0',
                 'Оплата только через приложение: в боте вместо тарифов показывается фото и текст'),
                ('payment_app_only_file_id', '', 'Telegram file_id медиа для экрана «Оплата через приложение»'),
                ('payment_app_only_local', '', 'Локальный путь медиа «Оплата через приложение» (превью)'),
                ('payment_app_only_media_kind', 'photo', 'Тип медиа «Оплата через приложение»: photo / animation / video'),
            )
            _pao_existing = {s['key'] for s in settings_rows}
            if any(k not in _pao_existing for k, _, _ in _pao_seed):
                for k, v, d in _pao_seed:
                    await async_execute_db(
                        "INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (k, v, d),
                    )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            exists_platega_proxy = await async_query_db(
                "SELECT 1 FROM settings WHERE key = 'platega_proxy_url'", (), one=True,
            )
            if not exists_platega_proxy:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'platega_proxy_url',
                        '',
                        'Прокси для исходящих запросов к API Platega (HTTP/HTTPS/SOCKS). Пример: http://REDACTED@host:8080 или socks5://REDACTED_CONFIG_VALUE:1080. Пусто — напрямую. Резерв: PLATEGA_PROXY_URL.',
                    ),
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            exists_platega_api = await async_query_db(
                "SELECT 1 FROM settings WHERE key = 'platega_api_url'", (), one=True,
            )
            if not exists_platega_api:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'platega_api_url',
                        '',
                        'Platega: адрес API. Пусто — https://app.platega.io. Резерв: PLATEGA_API_URL.',
                    ),
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация кнопки «Доступ к сайту»
        try:
            exists_swb = await async_query_db("SELECT 1 FROM settings WHERE key = 'show_website_button'", (), one=True)
            if not exists_swb:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('show_website_button', '0', 'Показывать кнопку «Доступ к сайту» в главном меню бота (0/1)')
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            runtime_page_defaults = [
                (
                    'bot_url_page',
                    '',
                    'Ссылка на бота (https://t.me/username). Заполняется при каждом запуске бота, только просмотр.',
                ),
                (
                    'site_url_page',
                    '',
                    'Публичный URL сайта из SITE_URL (.env). Заполняется при каждом запуске бота, только просмотр.',
                ),
            ]
            for k, v, d in runtime_page_defaults:
                if k not in existing_keys_all:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (k, v, d),
                    )
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация настроек партнёрской программы
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            partner_defaults = [
                ('partner_percent_rub', '10', 'Процент партнёра в RUB от успешных платежей приглашённых (0-100)'),
                ('partner_min_withdraw_rub', '500', 'Минимальная сумма вывода партнёрского баланса в ₽ (кнопка в боте)'),
                ('bot_username', '', 'Имя Telegram-бота без @ для формирования ссылки партнёра'),
            ]
            for k, v, d in partner_defaults:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # перечитать после возможных вставок
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass
        
        # Автоинициализация настроек Remnawave
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            remnawave_keys = [
                ('remnawave_base_url', '', 'Remnawave: Base URL панели'),
                ('remnawave_api_token', '', 'REDACTED_CONFIG_VALUE'),
                ('remnawave_default_internal_squad_uuid', '', 'Remnawave: UUID внутреннего сквада при продлении'),
                ('remnawave_trial_internal_squad_uuid', '', 'Remnawave: UUID внутреннего сквада при регистрации (триал)'),
                ('remnawave_default_traffic_limit_gb', '0', 'Remnawave: лимит трафика для новых пользователей (ГБ, 0 = безлимит)'),
                ('remnawave_enabled', '0', 'Включить Remnawave'),
                ('remnawave_auto_traffic_renewal_enabled', '1', 'Автоматически продлевать трафик при продлении подписки Remnawave'),
                ('traffic_renewal_enabled', '1', 'Включить платное продление трафика для Remnawave'),
                ('remnawave_webhook_enabled', '0', 'Принимать вебхуки от Remnawave'),
                ('remnawave_health_check_enabled', '1', 'Проверять доступность панели Remnawave и уведомлять администратора'),
                ('remnawave_webhook_secret', '', 'Remnawave: секретный ключ для вебхуков (проверка подписи)'),
                ('remnawave_traffic_exhausted_squad_uuid', '', 'Remnawave: UUID squad при исчерпании трафика (NO LIMIT+)'),
                ('remnawave_no_limit_plus_on_trial', '0', 'Вкл No Limit+ при триале (тот же сброс, безлимит и squad, что после оплаты)'),
            ]
            for k, v, d in remnawave_keys:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # перечитать после возможных вставок
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass
        
        # Автоинициализация настройки бесплатного продления
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            if 'free_renewal_days' not in existing_keys_all:
                await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", ('free_renewal_days', '3', 'Количество дней для бесплатного продления подписки через кнопку "Продлить подписку бесплатно" в новостях'))
            # перечитать после возможной вставки
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass
        
        # Автоинициализация ключей IP-whitelist веб-админки
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            ipw_keys = [
                ('admin_ip_whitelist_enabled', '0',
                 'Включить ограничение доступа в веб-админку по IP-адресам (0/1). '
                 'При включении: запросы извне белого списка получают 404. '
                 'Loopback (REDACTED_CONFIG_VALUE, ::1) разрешён всегда. Сброс через SQLite: '
                 "UPDATE settings SET value='0' WHERE key='admin_ip_whitelist_enabled'"),
                ('admin_ip_whitelist', '',
                 'Список разрешённых IP/CIDR через запятую '
                 '(например: 192.0.2.1, 192.0.2.1/24, 2001:db8::/32). '
                 'Применяется только если admin_ip_whitelist_enabled=1.'),
            ]
            for k, v, d in ipw_keys:
                if k not in existing_keys_all:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (k, v, d),
                    )
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация настроек rate limiting
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            rate_limit_keys = [
                ('bot_rate_limit_enabled', '1', 'Включить ограничение частоты запросов (rate limiting) для защиты от спама'),
                ('bot_rate_limit_message_max', '10', 'Максимальное количество сообщений от одного пользователя за период (rate limiting)'),
                ('bot_rate_limit_message_window', '60', 'Период времени в секундах для ограничения сообщений (rate limiting)'),
                ('bot_rate_limit_callback_max', '30', 'Максимальное количество нажатий кнопок от одного пользователя за период (rate limiting)'),
                ('bot_rate_limit_callback_window', '60', 'Период времени в секундах для ограничения нажатий кнопок (rate limiting)'),
                ('bot_rate_limit_message_text', '⏳ Слишком много сообщений. Пожалуйста, подождите немного перед следующим запросом.', 'Текст сообщения при превышении лимита запросов'),
            ]
            for k, v, d in rate_limit_keys:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # перечитать после возможных вставок
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация сервисного режима бота
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            maintenance_keys = [
                ('bot_maintenance_enabled', '0', 'Сервисный режим: бот отвечает заглушкой на сообщения и кнопки (0/1)'),
                ('bot_maintenance_message', 'К сожалению, бот находится на технических работах. Попробуйте позже.', 'Текст заглушки сервисного режима'),
            ]
            for k, v, d in maintenance_keys:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация настроек платежей (для существующих БД)
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            payment_extra_keys = [
                ('tgstar_rub_per_star', '2.0',
                 'Курс TG Stars: сколько ₽ за 1 ⭐. Используется для конвертации '
                 'рублёвых тарифов в звёзды при создании инвойса. Пример: при 2.0 — '
                 'тариф 1000 ₽ → 500 ⭐.'),
            ]
            for k, v, d in payment_extra_keys:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        # Автоинициализация Алькатрас (анти-DDoS xuiweb)
        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            alkatras_keys = [
                ('alkatras_enabled', '0', 'Алькатрас: анти-DDoS фильтр выдачи подписки в xuiweb (0/1)'),
                ('alkatras_min_registration_days', '30', 'Алькатрас: мин. возраст аккаунта в днях (0 = не проверять)'),
                ('alkatras_min_successful_payments', '1', 'Алькатрас: мин. число успешных платежей (0 = не проверять)'),
                ('alkatras_min_traffic_gb', '1', 'Алькатрас: мин. суммарный трафик пользователя в ГБ (0 = не проверять)'),
                ('alkatras_stub_line1', 'Тех работы', 'Алькатрас: текст заглушки (строка 1)'),
                ('alkatras_stub_line2', 'Приносим свои извинения', 'Алькатрас: текст заглушки (строка 2)'),
            ]
            for k, v, d in alkatras_keys:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            if 'xuiweb_rw_hwid_sync_enabled' in existing_keys_all:
                await async_execute_db(
                    "DELETE FROM settings WHERE key = ?",
                    ('xuiweb_rw_hwid_sync_enabled',),
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
            if 'devices_delete_requires_payment' not in existing_keys_all:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'devices_delete_requires_payment',
                        '0',
                        'Пока нет успешной оплаты подписки, удаление устройства скрыто в боте и кабинете. Докупка трафика и лимит устройств не считаются.',
                    ),
                )
                settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
            existing_keys_all = [r['key'] for r in settings_rows]
            if 'restore_clients_enabled' not in existing_keys_all:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'restore_clients_enabled',
                        '0',
                        'Опасный раздел. Используйте только при полной потере данных Remnawave.',
                    ),
                )
            await async_execute_db(
                "UPDATE settings SET description = ? WHERE key = ?",
                (
                    'Опасный раздел. Используйте только при полной потере данных Remnawave.',
                    'restore_clients_enabled',
                ),
            )
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        try:
            existing_keys_all = [r['key'] for r in settings_rows]
            rd_keys = [
                ('return_discount_enabled', '0',
                 'Скидка возвращения: предложить скидку на продление клиентам, у которых подписка истекла (0/1)'),
                ('return_discount_percent', '20',
                 'Скидка возвращения: процент скидки на тарифы продления (1–90)'),
                ('return_discount_delay_days', '3',
                 'Скидка возвращения: через сколько суток после истечения предлагать скидку'),
                ('return_discount_notify_max', '3',
                 'Скидка возвращения: сколько Telegram-уведомлений отправить (сайт не уведомляем)'),
                ('return_discount_notify_interval_hours', '24',
                 'Скидка возвращения: пауза между Telegram-уведомлениями, часы'),
                ('host_load_enabled', '0',
                 'Подстановка [load] в имени хоста: онлайн всех подключённых нод хоста складывается и делится на тег ONLINE:N. '
                 '🟢 до 39%, 🟡 40–69%, 🟠 70–89%, 🔴 от 90%. Нет тега, ноды или данных — [load] стирается.'),
                ('happ_ios_hwid_rebind_enabled', '0',
                 'Happ на iOS: если на подписке одно устройство той же модели и версии iOS, '
                 'а клиент открыл подписку в более новой версии Happ — перезаписать HWID и версию приложения. '
                 'Два устройства с одной моделью и одной iOS не трогаем.'),
                ('dns_index_enabled', '1',
                 'Раз в 5 минут собирать домены и поддомены Cloudflare и Timeweb DNS (A/AAAA) в память. '
                 'В редакторе хостов: ввели IP в адрес — для SNI и Host подсказываются привязанные домены. '
                 'Без токенов API_CF_DNS / API_TW_DNS в .env задача не запускается.'),
            ]
            for k, v, d in rd_keys:
                if k not in existing_keys_all:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception:
            pass

        grouped_settings = {
            "🤖 Настройки бота": [],
            "🔗 Ссылки": [],
            "💳 Методы оплаты": [],
            "🎁 Скидка возвращения": [],
            "👥 Реферальная система": [],
            "💠 Партнёрская программа": [],
            "⚙️ Системные настройки": [],
            "🔒 Безопасность": [],
        }

        for setting in settings_rows:
            # Только UI: ключ остаётся в БД и в app_conf
            if setting['key'] == 'platega_enabled_methods':
                continue
            # IP-whitelist рендерится в отдельной карточке внутри «🔒 Безопасность»
            # (см. шаблон settings_general.html, блок ipw-card) — не дублируем.
            if setting['key'] in ('admin_ip_whitelist', 'admin_ip_whitelist_enabled'):
                continue
            # Алькатрас — отдельная карточка в «🔒 Безопасность»
            if setting['key'].startswith('alkatras_'):
                continue
            # Control alerts — отдельная карточка в «⚙️ Системные»
            if setting['key'].startswith('control_alerts_'):
                continue
            # Legacy: токен 2ip.ru — GeoIP теперь через ip66.mmdb
            if setting['key'] == 'web_2ip_token':
                continue
            # Legacy: дневной лимит рефералов больше не используется
            if setting['key'] == 'referral_limit_per_day':
                continue
            if setting['key'] == 'xuiweb_rw_hwid_sync_enabled':
                continue
            # Legacy 3X-UI: фоновые задачи удалены из планировщика
            if setting['key'] in (
                'cleanup_disabled_clients_enabled',
                'server_health_check_enabled',
                'server_health_check_interval_minutes',
            ) or setting['key'].startswith('cleanup_'):
                continue
            # Оплата через приложение — отдельная карточка в «💳 Методы оплаты»
            if setting['key'].startswith('payment_app_only_'):
                continue
            if setting['key'].startswith('return_discount_'):
                grouped_settings["🎁 Скидка возвращения"].append(setting)
            elif (setting['key'].startswith('show_payment_') or
                setting['key'].startswith('yookassa_') or
                (setting['key'].startswith('tgstar_') and setting['key'] != 'tgstar_provider_token') or
                setting['key'].startswith('cryptobot_') or
                setting['key'].startswith('yoomoney_') or
                setting['key'].startswith('platega_') or
                setting['key'].startswith('paydex_') or
                setting['key'].startswith('wata') or
                setting['key'].startswith('manual_')):
                grouped_settings["💳 Методы оплаты"].append(setting)
            elif (setting['key'].startswith('ref_') or setting['key'].startswith('referral_')):
                grouped_settings["👥 Реферальная система"].append(setting)
            elif setting['key'] in ('partner_percent_rub', 'partner_min_withdraw_rub', 'bot_username', 'show_partner_program_button'):
                grouped_settings["💠 Партнёрская программа"].append(setting)
            elif setting['key'] in ('bot_channel_link', 'bot_custom_url', 'web_privacy_policy_link',
                                    'web_user_agreement_link', 'support_link', 'support_custom_link'):
                # Только URL; подписи кнопок — в /settings/buttons
                grouped_settings["🔗 Ссылки"].append(setting)
            elif (setting['key'].startswith('bot_rate_limit') or
                  setting['key'] == 'bot_protection_enabled'):
                # Тексты защиты от ботов — в /settings/texts → «Защита от ботов»
                grouped_settings["🔒 Безопасность"].append(setting)
            elif (setting['key'].startswith('bot_maintenance')
                  or setting['key'] == 'devices_delete_requires_payment'
                  or setting['key'] == 'restore_clients_enabled'
                  or setting['key'] == 'host_load_enabled'
                  or setting['key'] == 'happ_ios_hwid_rebind_enabled'
                  or setting['key'] == 'dns_index_enabled'
                  or setting['key'] == 'admin_ids'
                  or (setting['key'].startswith('notify_bot_')
                      and setting['key'] != 'notify_bot_status_interval_minutes')):
                grouped_settings["⚙️ Системные настройки"].append(setting)
            elif (setting['key'].startswith('bot_') or setting['key'] in (
                    'project_name','trial_days','trial_limit_ip','free_renewal_days','connect_page_url','sub_page_url','sub_page_url2','site_url_page') or
                  (setting['key'].startswith('show_') and not setting['key'].startswith('show_payment_'))):
                if setting['key'] not in ('bot_protection_text', 'bot_protection_success_text', 'bot_protection_wrong_text',
                                         'show_change_server_button', 'show_multi_server_button',
                                         'bot_channel_link', 'bot_custom_url', 'bot_protection_enabled',
                                         'bot_rate_limit_enabled', 'bot_rate_limit_message_max', 'bot_rate_limit_message_window',
                                         'bot_rate_limit_callback_max', 'bot_rate_limit_callback_window', 'bot_rate_limit_message_text'):
                    grouped_settings["🤖 Настройки бота"].append(setting)
            elif (setting['key'].startswith('remnawave_') or
                  setting['key'] == 'traffic_renewal_enabled'):
                pass  # раздел «Панели → Remnawave → Настройки»
            elif ((setting['key'].startswith('admin_') and setting['key'] not in ['admin_text_promo_code_created','admin_text_promo_codes_menu','admin_ids']) or
                  (setting['key'].startswith('web_') and setting['key'] not in ('web_page_link','web_admin_port')) or
                  setting['key'] in ('email_domain', 'telegram_proxy_url')):
                grouped_settings["⚙️ Системные настройки"].append(setting)

        grouped_settings["👥 Реферальная система"].sort(
            key=lambda s: (0 if s['key'] == 'referral_program_enabled' else 1, s['key'])
        )

        def sort_payment_settings(settings_list):
            order = {
                'show_payment_yookassa': 1,
                'show_payment_tgstar': 2,
                'tgstar_rub_per_star': 3,
                'show_payment_cryptobot': 4,
                'show_payment_yoomoney': 5,
                'show_payment_promo_code': 6,
                'show_payment_platega': 7,
                'show_payment_paydex': 7.5,
                'show_payment_wata': 8,
                'show_payment_wata2': 8.5,
                'yookassa_shop_id': 9,
                'yookassa_secret_key': 10,
                'yookassa_proxy_url': 11,
                'cryptobot_token': 12,
                'yoomoney_token': 12,
                'yoomoney_account': 13,
                'yoomoney_notification_secret': 14,
                'platega_merchant_id': 15,
                'platega_api_secret': 16,
                'platega_api_url': 16.05,
                'platega_proxy_url': 16.1,
                'paydex_secret_key': 16.2,
                'paydex_webhook_secret': 16.4,
                'REDACTED_CONFIG_VALUE': 17,
                'wata_terminal_public_id': 18,
                'REDACTED_CONFIG_VALUE': 19,
                'wata2_terminal_public_id': 20,
            }
            return sorted(settings_list, key=lambda s: order.get(s['key'], 999))

        def sort_links_settings(settings_list):
            """Порядок полей только с URL (кнопки — в /settings/buttons)."""
            order = {
                'bot_channel_link': 1,
                'bot_custom_url': 2,
                'web_user_agreement_link': 3,
                'web_privacy_policy_link': 4,
                'support_link': 5,
                'support_custom_link': 6,
            }
            return sorted(settings_list, key=lambda s: order.get(s['key'], 999))

        def sort_security_settings(settings_list):
            """Сортирует настройки безопасности (без текстов капчи — они в /settings/texts)."""
            order = {
                'bot_protection_enabled': 1,
                'bot_rate_limit_enabled': 2,
                'bot_rate_limit_message_max': 3,
                'bot_rate_limit_message_window': 4,
                'bot_rate_limit_callback_max': 5,
                'bot_rate_limit_callback_window': 6,
                'bot_rate_limit_message_text': 7,
            }
            return sorted(settings_list, key=lambda s: order.get(s['key'], 999))

        def sort_bot_settings(settings_list):
            """Сортирует настройки бота, чтобы trial_days и free_renewal_days были рядом"""
            order = {
                'project_name': 1,
                'trial_days': 2,
                'free_renewal_days': 3,
                'trial_limit_ip': 4,
                'show_website_button': 5,
                'connect_page_url': 6,
                'sub_page_url': 7,
                'sub_page_url2': 7.5,
                'bot_url_page': 8,
                'site_url_page': 9,
            }
            # Сортируем: сначала по порядку из словаря, потом по алфавиту
            return sorted(settings_list, key=lambda s: (order.get(s['key'], 999), s['key']))

        def sort_system_settings(settings_list):
            order = {
                'REDACTED_CONFIG_VALUE': 0,
                'admin_ids': 1,
                'bot_maintenance_enabled': 2,
                'bot_maintenance_message': 3,
                'devices_delete_requires_payment': 5,
                'restore_clients_enabled': 6,
                'host_load_enabled': 7,
                'happ_ios_hwid_rebind_enabled': 8,
                'dns_index_enabled': 9,
            }
            return sorted(settings_list, key=lambda s: (order.get(s['key'], 999), s['key']))

        grouped_settings["💳 Методы оплаты"] = sort_payment_settings(grouped_settings["💳 Методы оплаты"])
        grouped_settings["🔗 Ссылки"] = sort_links_settings(grouped_settings["🔗 Ссылки"])
        grouped_settings["🔒 Безопасность"] = sort_security_settings(grouped_settings["🔒 Безопасность"])
        grouped_settings["🤖 Настройки бота"] = sort_bot_settings(grouped_settings["🤖 Настройки бота"])
        grouped_settings["⚙️ Системные настройки"] = sort_system_settings(grouped_settings["⚙️ Системные настройки"])
        grouped_settings["🎁 Скидка возвращения"] = sorted(
            grouped_settings["🎁 Скидка возвращения"],
            key=lambda s: {
                'return_discount_enabled': 1,
                'return_discount_percent': 2,
                'return_discount_delay_days': 3,
                'return_discount_notify_max': 4,
                'return_discount_notify_interval_hours': 5,
            }.get(s['key'], 99),
        )

        # ── Карточки платёжных провайдеров для settings_general.html ─────────
        # Шаблон рисует группы (иконка + master-тумблер + поля) вместо плоского
        # списка. master-тумблер вынесен в head карточки (включить/выключить
        # провайдер), остальные ключи — в body. Иконки лежат в static/play/.
        # ВАЖНО: ключ структуры называется 'fields', а не 'keys', иначе в Jinja
        # `grp.keys` подставит метод dict.keys (а не наш массив).
        # webhook_path: совпадает с тем, что main.py выводит при старте бота
        # (см. main.py: «logger.info(... YooKassa: {connect_url}/yookassa/webhook ...)»).
        # У Remnawave своя страница «Панели → Remnawave», поэтому здесь его нет.
        _PAY_GROUPS_DEF = [
            {'id': 'yookassa',  'name': 'YooKassa',       'icon': 'play/yookassa.svg',
             'sub': 'Карты · СБП',                'master': 'show_payment_yookassa',
             'fields': ['yookassa_sbp_only', 'yookassa_shop_id', 'yookassa_secret_key', 'yookassa_proxy_url'],
             'webhook_path': '/yookassa/webhook'},
            {'id': 'tgstar',    'name': 'Telegram Stars', 'icon': 'play/stars.svg',
             'sub': 'Внутренняя валюта Telegram', 'master': 'show_payment_tgstar',
             'fields': ['tgstar_rub_per_star'],
             'webhook_path': ''},  # вебхук не нужен — оплата через Bot API
            {'id': 'cryptobot', 'name': 'CryptoBot',      'icon': 'play/cryptobot.svg',
             'sub': 'Криптовалюты через @CryptoBot', 'master': 'show_payment_cryptobot',
             'fields': ['cryptobot_token'],
             'webhook_path': '/cryptobot/'},
            {'id': 'yoomoney',  'name': 'YooMoney',       'icon': 'play/yoomoney.svg',
             'sub': 'Кошелёк ЮMoney',             'master': 'show_payment_yoomoney',
             'fields': ['yoomoney_token', 'yoomoney_account', 'yoomoney_notification_secret'],
             'webhook_path': '/yoomoney/'},
            {'id': 'platega',   'name': 'Platega',        'icon': 'play/platega.svg',
             'sub': 'СБП / QR через Platega',     'master': 'show_payment_platega',
             'fields': ['platega_merchant_id', 'platega_api_secret', 'platega_api_url', 'platega_proxy_url'],
             'webhook_path': '/platega/callback'},
            {'id': 'paydex',    'name': 'Paydex',         'icon': 'play/paydex.svg',
             'sub': 'СБП / карты',                'master': 'show_payment_paydex',
             'fields': ['paydex_secret_key', 'paydex_webhook_secret'],
             'webhook_path': '/paydex/webhook'},
            {'id': 'wata',      'name': 'Wata',           'icon': 'play/wata.svg',
             'sub': 'Карты / СБП через Wata',     'master': 'show_payment_wata',
             'fields': ['REDACTED_CONFIG_VALUE', 'wata_terminal_public_id'],
             'webhook_path': '/wata/webhook'},
            {'id': 'wata2',     'name': 'Wata 2',         'icon': 'play/wata.svg',
             'sub': 'Второй терминал Wata, те же тарифы', 'master': 'show_payment_wata2',
             'fields': ['REDACTED_CONFIG_VALUE', 'wata2_terminal_public_id'],
             'webhook_path': '/wata/webhook'},
        ]
        _PAY_OTHER_KEYS = [
            'show_payment_promo_code',
            'show_payment_manual',
            'manual_transfer_link_30',
            'manual_transfer_link_60',
            'manual_transfer_link_90',
        ]
        # connect_page_url из настроек (то же значение, что main.py использует
        # для вывода вебхуков при старте). Нормализуем: убираем хвостовой '/'.
        _connect_url = ''
        try:
            _connect_url = next(
                (s['value'] for s in settings_rows if s['key'] == 'connect_page_url'),
                '',
            ) or ''
        except Exception:
            _connect_url = ''
        _connect_url = (_connect_url or '').strip().rstrip('/')

        _pay_settings_map = {s['key']: s for s in grouped_settings["💳 Методы оплаты"]}
        payment_groups = []
        _known_pay_keys = set()
        for grp in _PAY_GROUPS_DEF:
            master = _pay_settings_map.get(grp['master'])
            field_settings = [
                _pay_settings_map[k] for k in grp['fields'] if k in _pay_settings_map
            ]
            if master is None and not field_settings:
                continue
            webhook_path = grp.get('webhook_path') or ''
            webhook_url = (_connect_url + webhook_path) if (_connect_url and webhook_path) else ''
            payment_groups.append({
                'id': grp['id'],
                'name': grp['name'],
                'icon': grp['icon'],
                'sub': grp['sub'],
                'master': master,
                'fields': field_settings,
                'webhook_path': webhook_path,
                'webhook_url': webhook_url,
            })
            _known_pay_keys.add(grp['master'])
            _known_pay_keys.update(grp['fields'])
        payment_other = [
            _pay_settings_map[k] for k in _PAY_OTHER_KEYS if k in _pay_settings_map
        ]
        _known_pay_keys.update(_PAY_OTHER_KEYS)
        _known_pay_keys.add('payment_methods_order')
        payment_leftover = [
            s for s in grouped_settings["💳 Методы оплаты"]
            if s['key'] not in _known_pay_keys
        ]

        import json as _json
        from payment_methods import (
            parse_payment_order, PAYMENT_METHOD_LABELS, SETTINGS_ORDER_KEY,
            DEFAULT_BOT_ORDER,
        )
        _pm_order_row = await async_query_db(
            "SELECT value FROM settings WHERE key = ?", (SETTINGS_ORDER_KEY,), one=True,
        )
        _pm_order_raw = (_pm_order_row.get('value') if _pm_order_row else '') or ''
        bot_payment_order = parse_payment_order(_pm_order_raw, 'bot')
        _settings_cur = {r['key']: (r['value'] or '') for r in (settings_rows or [])}
        _icon_by_id = {g['id']: g['icon'] for g in _PAY_GROUPS_DEF}
        from button_registry import BUTTON_REGISTRY_MAP, style_meta_keys
        from payment_methods import PAYMENT_METHODS, is_payment_method_available
        payment_order_meta = {}
        for mid in bot_payment_order:
            pm = PAYMENT_METHODS.get(mid)
            if not pm:
                continue
            btn_key = pm['btn_key']
            sk, _ = style_meta_keys(btn_key)
            reg = BUTTON_REGISTRY_MAP.get(btn_key, {})
            payment_order_meta[mid] = {
                'id': mid,
                'label': PAYMENT_METHOD_LABELS.get(mid, mid),
                'text': _settings_cur.get(btn_key, reg.get('default_text', '')),
                'style': (_settings_cur.get(sk, '') or '').strip().lower(),
                'enabled': is_payment_method_available(mid, conf=_settings_cur),
                'bot_only': 'site' not in pm.get('scopes', ()),
                'icon': _icon_by_id.get(mid, ''),
            }
        payment_order_items = [
            {'id': m, 'label': PAYMENT_METHOD_LABELS.get(m, m)} for m in bot_payment_order
        ]
        payment_methods_order_json = _json.dumps(bot_payment_order, ensure_ascii=False)
        default_payment_methods_order_json = _json.dumps(DEFAULT_BOT_ORDER, ensure_ascii=False)
        _order_index = {m: i for i, m in enumerate(bot_payment_order)}
        payment_groups.sort(key=lambda g: _order_index.get(g['id'], 999))

        from web_admin.routes.news import _build_preview_url
        _pao_local = (_settings_cur.get('payment_app_only_local') or '').strip()
        payment_app_only = {
            'enabled': (_settings_cur.get('payment_app_only_enabled') or '0') == '1',
            'file_id': (_settings_cur.get('payment_app_only_file_id') or '').strip(),
            'media_kind': (_settings_cur.get('payment_app_only_media_kind') or 'photo').strip() or 'photo',
            'preview_url': _build_preview_url(_pao_local) if _pao_local else '',
        }

        # ── Контекст IP whitelist для UI ─────────────────────────────────
        registration_protection_method = 'none'
        try:
            bot_protection_row = await async_query_db("SELECT value FROM settings WHERE key = 'bot_protection_enabled'", (), one=True)
            channel_subscription_row = await async_query_db("SELECT value FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_enabled'", (), one=True)
            
            bot_protection_value = bot_protection_row['value'] if bot_protection_row else '0'
            channel_subscription_value = channel_subscription_row['value'] if channel_subscription_row else '0'
            
            current_app.logger.info(f"[SETTINGS] Текущие значения: bot_protection={bot_protection_value}, channel_REDACTED_CONFIG_VALUE={channel_subscription_value}")
            
            # Если оба включены - это ошибка, исправляем (приоритет у bot_protection)
            if bot_protection_value == '1' and channel_subscription_value == '1':
                current_app.logger.warning("[SETTINGS] Обнаружено, что оба метода защиты включены одновременно! Отключаем channel_REDACTED_CONFIG_VALUE.")
                await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", ('0', 'channel_REDACTED_CONFIG_VALUE_enabled'))
                channel_subscription_value = '0'
            
            if bot_protection_value == '1':
                registration_protection_method = 'bot_protection'
            elif channel_subscription_value == '1':
                registration_protection_method = 'channel_REDACTED_CONFIG_VALUE'
            else:
                registration_protection_method = 'none'
            
            current_app.logger.info(f"[SETTINGS] Определен метод защиты: {registration_protection_method}")
        except Exception as e:
            current_app.logger.error(f"Ошибка определения метода защиты: {e}")
            registration_protection_method = 'none'
        
        # Получаем значения настроек для подписки на канал
        channel_subscription_username = ''
        channel_subscription_username_desc = 'Username или ID канала для обязательной подписки'
        channel_subscription_message = ''
        channel_subscription_message_desc = 'Текст сообщения при запросе подписки на канал'
        
        try:
            # Инициализируем настройки, если их нет
            username_exists = await async_query_db("SELECT 1 FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_username'", (), one=True)
            if not username_exists:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('channel_REDACTED_CONFIG_VALUE_username', '', 'Username или ID канала для обязательной подписки (например: @my_channel или -1001234567890)')
                )
            
            message_exists = await async_query_db("SELECT 1 FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_message'", (), one=True)
            if not message_exists:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('channel_REDACTED_CONFIG_VALUE_message', 'Для получения пробного периода необходимо подписаться на наш канал.', 'Текст сообщения при запросе подписки на канал')
                )
            
            # Получаем значения
            username_row = await async_query_db("SELECT value, description FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_username'", (), one=True)
            if username_row:
                channel_subscription_username = username_row.get('value', '')
                channel_subscription_username_desc = username_row.get('description', 'Username или ID канала для обязательной подписки')
            
            message_row = await async_query_db("SELECT value, description FROM settings WHERE key = 'channel_REDACTED_CONFIG_VALUE_message'", (), one=True)
            if message_row:
                channel_subscription_message = message_row.get('value', '')
                channel_subscription_message_desc = message_row.get('description', 'Текст сообщения при запросе подписки на канал')
            
            # Обновляем список настроек после возможной вставки
            settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        except Exception as e:
            current_app.logger.error(f"Ошибка получения настроек подписки на канал: {e}")

        # Настройки модератора (для карточки, видимой только админу)
        moderator_web_password = ''
        moderator_sections = []
        try:
            mp_row = await async_query_db("SELECT value FROM settings WHERE key = 'moderator_web_password'", (), one=True)
            ms_row = await async_query_db("SELECT value FROM settings WHERE key = 'moderator_sections'", (), one=True)
            if mp_row and mp_row.get('value'):
                moderator_web_password = mp_row['value']
            if ms_row and ms_row.get('value'):
                import json as _json
                try:
                    moderator_sections = _json.loads(ms_row['value'])
                    if not isinstance(moderator_sections, list):
                        moderator_sections = []
                except Exception:
                    moderator_sections = []
        except Exception:
            pass

        # ── Контекст IP whitelist для UI ─────────────────────────────────
        # current_client_ip показывается в карточке (можно «Добавить мой IP»).
        ipw_client_ip = ''
        ipw_raw = ''
        ipw_enabled = False
        try:
            from web_admin.core.ip_whitelist import (
                resolve_client_ip, parse_cidr_list,
            )
            _ip = resolve_client_ip(request)
            ipw_client_ip = str(_ip) if _ip is not None else ''
            ipw_enabled_row = await async_query_db(
                "SELECT value FROM settings WHERE key = 'admin_ip_whitelist_enabled'", (), one=True,
            )
            ipw_value_row = await async_query_db(
                "SELECT value FROM settings WHERE key = 'admin_ip_whitelist'", (), one=True,
            )
            ipw_enabled = bool(ipw_enabled_row and (ipw_enabled_row.get('value') or '').strip() == '1')
            ipw_raw = (ipw_value_row.get('value') if ipw_value_row else '') or ''
            ipw_nets, _ = parse_cidr_list(ipw_raw)
            ipw_rules = [str(n) for n in ipw_nets]
        except Exception as _wl_ctx_e:
            current_app.logger.warning(f"[WHITELIST] ctx load error: {_wl_ctx_e}")
            ipw_rules = []

        # ── Контекст Алькатрас (анти-DDoS xuiweb) ────────────────────────
        alkatras_enabled = False
        alkatras_min_registration_days = '30'
        alkatras_min_successful_payments = '1'
        alkatras_min_traffic_gb = '1'
        alkatras_stub_line1 = 'Тех работы'
        alkatras_stub_line2 = 'Приносим свои извинения'
        try:
            _alk_rows = {
                r['key']: (r.get('value') or '')
                for r in await async_query_db(
                    "SELECT key, value FROM settings WHERE key LIKE 'alkatras_%'",
                )
            }
            alkatras_enabled = (_alk_rows.get('alkatras_enabled') or '0').strip() == '1'
            alkatras_min_registration_days = _alk_rows.get('alkatras_min_registration_days') or '30'
            alkatras_min_successful_payments = _alk_rows.get('alkatras_min_successful_payments') or '1'
            alkatras_min_traffic_gb = _alk_rows.get('alkatras_min_traffic_gb') or '1'
            alkatras_stub_line1 = _alk_rows.get('alkatras_stub_line1') or 'Тех работы'
            alkatras_stub_line2 = _alk_rows.get('alkatras_stub_line2') or 'Приносим свои извинения'
        except Exception as _alk_ctx_e:
            current_app.logger.warning(f"[ALKATRAS] ctx load error: {_alk_ctx_e}")

        notify_bot_ui = {'token_set': False, 'polling': False, 'admins': [], 'topics': []}
        try:
            from web_admin.core.notify_bot import notify_status_for_ui
            notify_bot_ui = await notify_status_for_ui()
        except Exception as _nb_ctx_e:
            current_app.logger.warning(f"[NOTIFY-BOT] ctx load error: {_nb_ctx_e}")

        return await render_template('settings_general.html',
                                   grouped_settings=grouped_settings,
                                   payment_app_only=payment_app_only,
                                   payment_groups=payment_groups,
                                   payment_other=payment_other,
                                   payment_leftover=payment_leftover,
                                   payment_order_items=payment_order_items,
                                   payment_order_meta=payment_order_meta,
                                   payment_methods_order=bot_payment_order,
                                   default_payment_methods_order=DEFAULT_BOT_ORDER,
                                   payment_methods_order_json=payment_methods_order_json,
                                   default_payment_methods_order_json=default_payment_methods_order_json,
                                   payment_method_labels=PAYMENT_METHOD_LABELS,
                                   registration_protection_method=registration_protection_method,
                                   channel_subscription_username=channel_subscription_username,
                                   channel_subscription_username_desc=channel_subscription_username_desc,
                                   channel_subscription_message=channel_subscription_message,
                                   channel_subscription_message_desc=channel_subscription_message_desc,
                                   moderator_web_password=moderator_web_password,
                                   moderator_sections=moderator_sections,
                                   ipw_client_ip=ipw_client_ip,
                                   ipw_enabled=ipw_enabled,
                                   ipw_raw=ipw_raw,
                                   ipw_rules=ipw_rules,
                                   alkatras_enabled=alkatras_enabled,
                                   alkatras_min_registration_days=alkatras_min_registration_days,
                                   alkatras_min_successful_payments=alkatras_min_successful_payments,
                                   alkatras_min_traffic_gb=alkatras_min_traffic_gb,
                                   alkatras_stub_line1=alkatras_stub_line1,
                                   alkatras_stub_line2=alkatras_stub_line2,
                                   notify_bot_ui=notify_bot_ui,
                                   dns_index_ui=_dns_index_ui())


    @admin_bp_instance.route('/settings/notify-bot/restore-topics', methods=['POST'])
    async def notify_bot_restore_topics():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.core.notify_bot import restore_topics
        try:
            result = await restore_topics()
        except Exception as e:
            current_app.logger.error(f"[NOTIFY-BOT] restore: {e}", exc_info=True)
            await flash(f'Не удалось восстановить топики: {e}', 'danger')
            return redirect(url_for('admin.settings_general'))
        if not result.get('ok') and result.get('error') and not result.get('revived') and not result.get('created'):
            await flash(result['error'], 'warning')
        else:
            msg = (
                f'Топики: оживлено {result.get("revived", 0)}, '
                f'создано {result.get("created", 0)} '
                f'(админов: {result.get("admins", 0)}).'
            )
            extra = result.get('error') or ''
            if extra:
                msg += f' {extra}'
            await flash(msg, 'success' if result.get('ok') else 'warning')
        return redirect(url_for('admin.settings_general'))


    @admin_bp_instance.route('/settings/reset-session-key', methods=['POST'])
    async def reset_web_admin_secret_key():
        """Стирает ключ сессий. Новый появится при следующем запуске веб-админки."""
        from web_admin.run import current_user
        from web_admin.async_db import async_execute_db
        if not current_user.is_admin:
            return '', 403
        await async_execute_db(
            "UPDATE settings SET value = '' WHERE key = ?",
            ('web_admin_secret_key',),
        )
        secret_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            '.web_admin_secret_key',
        )
        try:
            if os.path.exists(secret_file):
                os.remove(secret_file)
        except OSError as exc:
            current_app.logger.warning('[SETTINGS] Не удалось удалить файл ключа сессий: %s', exc)
        current_app.logger.info('[SETTINGS] Ключ сессий стёрт, новый будет при перезапуске веб-админки')
        await flash(
            'Ключ сессий стёрт. Новый появится после перезапуска сервиса веб-админки.',
            'success',
        )
        return redirect(url_for('admin.settings_general'))


    @admin_bp_instance.route('/settings/texts', methods=['GET', 'POST'])
    async def settings_texts():
        from web_admin.async_db import async_execute_db, async_query_db
        if request.method == 'POST':
            form = await request.form
            validation_errors: list[str] = []
            for key, value in form.items():
                if is_html_text_setting_key(key):
                    ok, msgs = validate_telegram_html(value or '')
                    if not ok:
                        validation_errors.append(f'{key}: {"; ".join(msgs)}')
            if validation_errors:
                await flash(
                    'HTML-ошибки в текстах — сохранение отменено: '
                    + ' | '.join(validation_errors[:3])
                    + ('…' if len(validation_errors) > 3 else ''),
                    'danger',
                )
                return redirect(url_for('admin.settings_texts'))
            for key, value in form.items():
                if key == 'btn_menu_my_REDACTED_CONFIG_VALUE':
                    value = (value or '')[:12]
                await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            
            # Перезагружаем кэш настроек после сохранения
            try:
                await app_conf.load_settings()
            except Exception as e:
                current_app.logger.error(f"Ошибка перезагрузки кэша настроек: {e}")
            
            # Отправляем команду боту на перезагрузку настроек (только локально)
            try:
                bot_api_url = 'REDACTED_CONFIG_VALUE/api/reload-settings'
                async with httpx.AsyncClient(timeout=5.0) as client:
                    response = await client.post(bot_api_url)
                    if response.status_code == 200:
                        current_app.logger.info("Настройки бота успешно перезагружены через API")
                    else:
                        current_app.logger.warning(f"Не удалось перезагрузить настройки бота: HTTP {response.status_code}")
            except Exception as e:
                current_app.logger.warning(f"Ошибка при вызове API перезагрузки настроек бота: {e}")
            
            await flash('Тексты успешно обновлены!', 'success')
            r = redirect(url_for('admin.settings_texts') + '#saved')
            r.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            return r
        # Автодобавление ключей названий кнопок оплаты и рефералок
        try:
            existing_rows = await async_query_db("SELECT key FROM settings")
            existing = {r['key'] for r in existing_rows}
            ensure_btns = [
                ('btn_payment_manual', '💸 CloudTips(СБП-Картой)', 'Текст кнопки оплаты: Перевод/CloudTips'),
                ('btn_payment_yookassa', '💳 YooKassa', 'Текст кнопки оплаты: YooKassa'),
                ('btn_payment_tgstar', '⭐️ TG Star', 'Текст кнопки оплаты: Telegram Stars'),
                ('btn_payment_cryptobot', '💎 CryptoBot', 'Текст кнопки оплаты: CryptoBot'),
                ('btn_payment_yoomoney', '💰 YooMoney', 'Текст кнопки оплаты: YooMoney'),
                ('btn_payment_platega', '🏦 Platega (СБП)', 'Текст кнопки оплаты: Platega (СБП)'),
                ('btn_payment_paydex', '💳 Paydex', 'Текст кнопки оплаты: Paydex'),
                ('btn_payment_wata', '💳 Wata', 'Текст кнопки оплаты: Wata'),
                ('btn_payment_wata2', '💳 Wata 2', 'Текст кнопки оплаты: Wata 2'),
                ('btn_referral_share', '📤 Поделиться', 'Текст кнопки: Поделиться (рефералы)'),
                ('btn_referral_copy', '📋 Скопировать', 'Текст кнопки: Скопировать текст приглашения (рефералы)'),
                ('btn_referral_free_days', '🎁 Бесплатные дни', 'Текст кнопки: Бесплатные дни (рефералы)'),
                ('btn_activate_code', '🎟️ Оплатить кодом', 'Текст кнопки: Оплатить кодом'),
                ('btn_renew_30', 'Продлить на 30 дней', 'Текст кнопки продления на 30 дней (CloudTips)'),
                ('btn_renew_60', 'Продлить на 60 дней', 'Текст кнопки продления на 60 дней (CloudTips)'),
                ('btn_renew_90', 'Продлить на 90 дней', 'Текст кнопки продления на 90 дней (CloudTips)'),
                ('btn_bot_channel', '📣 Наш канал', 'Текст кнопки: Наш канал (ссылка задаётся в bot_channel_link)'),
                ('btn_bot_custom_url', '🔗 КастомURL', 'Текст кнопки: КастомURL (ссылка задаётся в bot_custom_url)'),
                ('btn_menu_my_REDACTED_CONFIG_VALUE', 'Моя подписка', 'Текст кнопки меню Mini App (≤12 символов)'),
                # Новые названия кнопок раздела "О сервисе"
                ('btn_user_agreement', '📄 Пользовательское соглашение', 'Текст кнопки: Пользовательское соглашение (для ссылки выше)'),
                ('btn_privacy_policy', '🔒 Политика конфиденциальности', 'Текст кнопки: Политика конфиденциальности (для ссылки выше)'),
                ('btn_support_link', '💬 Перейти в поддержку', 'Текст кнопки перехода в поддержку (для ссылки выше)'),
                ('btn_support_custom_link', '📞 Кастомная поддержка', 'Текст кнопки кастомной ссылки поддержки (для ссылки выше)')
            ]
            for k, v, d in ensure_btns:
                if k not in existing:
                    await async_execute_db("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", (k, v, d))
            # Текст для шаринга реферальной программы
            if 'text_referral_share' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('text_referral_share', 'Присоединяйся!', 'Текст кнопки Поделиться. {ref_link} — Telegram, {ref_link_url} — сайт. Оба подставляются в сообщение на своих местах.')
                )
            # Текст поддержки
            if 'text_support' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('text_support', '💬 <b>Поддержка</b>\n\nДля того, чтобы мы быстро вас нашли, скопируйте ваш ID заранее и отправьте в поддержку с проблемой, которая у вас случилась.\n\n📋 <b>Ваш ID для копирования:</b>\n\n<blockquote>{user_id}</blockquote>\n\n👇 Нажмите на текст выше, чтобы скопировать ваш ID, затем перейдите в поддержку.', 'Текст страницы поддержки. Используйте {user_id} для отображения ID пользователя')
                )
            # Текст об окончании трафика Remnawave
            if 'text_remnawave_traffic_exhausted' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('text_remnawave_traffic_exhausted', '⚠️ <b>Трафик закончился</b>\n\n📊 Использовано: {used_gb:.2f} GB из {limit_gb:.2f} GB\n\nБезлимитные серверы все равно доступны.\n\nДля продолжения пользования:\n• Докупите GB\n• Продлите подписку\n\nДля продления вернитесь на главную.', 'Текст сообщения об окончании трафика Remnawave. Переменные: {used_gb} - использовано GB, {limit_gb} - лимит GB')
                )
            if 'text_remnawave_traffic_trial' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_remnawave_traffic_trial',
                        '⚠️ <b>Трафик закончился</b>\n\n📊 Использовано: {used_gb:.2f} GB из {limit_gb:.2f} GB\n\nЧтобы продолжить пользоваться сервисом, продлите подписку.',
                        'Текст об окончании трафика, если ещё не было успешного продления подписки. Переменные: {used_gb}, {limit_gb}. Кнопка «Продлить подписку» добавляется автоматически.',
                    ),
                )
            if 'text_REDACTED_CONFIG_VALUE_expiring' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_REDACTED_CONFIG_VALUE_expiring',
                        '⏰ Ваша подписка заканчивается завтра! Не забудьте продлить, чтобы не потерять доступ.',
                        'Напоминание о скором завершении подписки (авто-уведомление в Telegram)',
                    ),
                )
            if 'text_REDACTED_CONFIG_VALUE_expired' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_REDACTED_CONFIG_VALUE_expired',
                        '😔 Ваша подписка истекла. Чтобы возобновить доступ, пожалуйста, продлите ее.',
                        'Текст, который получит пользователь, когда его подписка истечёт (авто-уведомление)',
                    ),
                )
            if 'text_return_discount' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_return_discount',
                        '🎁 <b>Специальное предложение</b>\n\n'
                        'Ваша подписка истекла, но мы будем рады вас видеть снова.\n\n'
                        'Скидка <b>{percent}%</b> на продление — действует на один платёж.',
                        'Скидка возвращения: текст Telegram-уведомления. Переменная: {percent}. Клиентам сайта не отправляется.',
                    ),
                )
            if 'text_REDACTED_CONFIG_VALUE_revoke' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_REDACTED_CONFIG_VALUE_revoke',
                        '⚠️ <b>Данные для подключения вашей подписки были сброшены</b>\n\n'
                        'Это могло произойти из-за:\n'
                        '• Нарушения правил сервиса\n'
                        '• Вашего запроса на сброс\n\n'
                        '🔑 <b>Новые данные для подключения готовы</b>\n'
                        '📱 Лимит устройств и срок подписки не изменились\n'
                        '📊 Использованный трафик сохранён\n\n'
                        '⚠️ <b>Важно:</b> После добавления новой подписки обязательно удалите старую '
                        'подписку из вашего клиента.\n\n'
                        'Нажмите кнопку ниже, чтобы получить новые данные для подключения.',
                        'Сообщение пользователю после «Сбросить подписку» (кнопка «Подключиться» добавляется автоматически)',
                    ),
                )
            if 'text_partner_program' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_partner_program',
                        '🤝 <b>Партнёрская программа</b>\n\n'
                        '<blockquote>'
                        '💰 <b>Баланс:</b> {balance_str} ₽\n'
                        '📊 <b>Процент отчислений:</b> {percent}%\n'
                        '👥 <b>Приглашено пользователей:</b> {ref_count}\n'
                        '💳 <b>Оплат от приглашённых:</b> {pay_count}\n'
                        '</blockquote>\n'
                        '{link_line}\n'
                        'Каждый раз когда ваш реферал оплачивает подписку — вы получаете '
                        '<b>{percent}%</b> от суммы на баланс.\n\n'
                        '<i>Минимальная сумма вывода: {min_withdraw} ₽</i>',
                        'Главный экран партнёрской программы. Переменные: {balance_str}, {percent}, {ref_count}, {pay_count}, {link_line}, {min_withdraw}',
                    ),
                )
            if 'text_partner_withdraw' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_partner_withdraw',
                        '💸 <b>Запрос на вывод средств</b>\n\n'
                        '💰 Ваш текущий баланс: <b>{balance_str} ₽</b>\n\n'
                        'Для вывода средств обратитесь в поддержку, указав:\n'
                        '• Ваш Telegram ID: <code>{user_id}</code>\n'
                        '• Желаемую сумму вывода\n'
                        '• Реквизиты для перевода',
                        'Экран «Запросить вывод» в партнёрской программе. Переменные: {balance_str}, {user_id}',
                    ),
                )
            if 'text_website_cabinet_no_email' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_website_cabinet_no_email',
                        '🌐 <b>Личный кабинет</b>\n\n'
                        '<blockquote>⚠️ <b>Необходима привязка Email</b>\n'
                        'Для доступа к сайту и сохранения вашей подписки, пожалуйста, '
                        'привяжите адрес электронной почты.</blockquote>\n\n'
                        '<i>Альтернативный доступ к подписке если Telegram не работает.</i>',
                        'Личный кабинет: email не привязан (кнопка «Привязать email» добавляется автоматически)',
                    ),
                )
            if 'text_website_cabinet_active' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_website_cabinet_active',
                        '🌐 <b>Личный кабинет</b>\n\n'
                        '<b>В кабинете вы можете:</b>\n'
                        '<i>• 💳 Оплатить или продлить подписку\n'
                        '• 🔑 Получить ключ подключения\n'
                        '• 📊 Следить за трафиком и сроком\n'
                        '• 📱 Управлять устройствами</i>\n\n'
                        'Нажмите кнопку ниже — вы войдёте автоматически.\n'
                        '<i>Ссылка действует 10 минут.</i>',
                        'Личный кабинет: email привязан, подписка активна (кнопка «Открыть кабинет» добавляется автоматически)',
                    ),
                )
            if 'text_website_cabinet_expired' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_website_cabinet_expired',
                        '🌐 <b>Личный кабинет</b>\n\n'
                        '❌ У вас закончилась подписка — продлите для полного доступа к личному кабинету.\n\n'
                        'Нажмите кнопку ниже — вы войдёте автоматически.\n'
                        '<i>Ссылка действует 10 минут.</i>',
                        'Личный кабинет: подписка истекла (кнопки «Открыть кабинет» и «Продлить» добавляются автоматически)',
                    ),
                )
            from src.texts import MY_DEVICES_TEXT_SEED
            for key, value, description in MY_DEVICES_TEXT_SEED:
                if key not in existing:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (key, value, description),
                    )
                else:
                    await async_execute_db(
                        "UPDATE settings SET description = ? WHERE key = ?",
                        (description, key),
                    )
            if 'text_device_upgrade_select' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_device_upgrade_select',
                        '📱 <b>Расширение лимита устройств</b>\n\n'
                        '📊 Текущий лимит: <b>{current_limit}</b>\n'
                        '📅 Подписка до: <b>{REDACTED_CONFIG_VALUE_end_date}</b>\n'
                        '⏳ Осталось: <b>{days_left} {days_left_word}</b>\n\n'
                        'Выберите новый лимит:',
                        'Расширение лимита: выбор нового лимита. Переменные: {current_limit}, {REDACTED_CONFIG_VALUE_end_date}, {days_left}, {days_left_word}',
                    ),
                )
            if 'text_device_upgrade_confirm' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_device_upgrade_confirm',
                        '📱 <b>Расширение лимита устройств</b>\n\n'
                        '🔄 Лимит: {old_limit} → <b>{new_limit} {new_limit_word}</b>\n'
                        '📅 Срок подписки: до <b>{REDACTED_CONFIG_VALUE_end_date}</b>\n'
                        '💰 К оплате: <b>{price}</b> (за {days_left} {days_left_word})\n'
                        '{monthly_line}\n'
                        'Выберите способ оплаты:',
                        'Расширение лимита: после выбора лимита. Переменные: {old_limit}, {new_limit}, {new_limit_word}, {REDACTED_CONFIG_VALUE_end_date}, {price}, {days_left}, {days_left_word}, {monthly_line}',
                    ),
                )
            if 'text_device_downgrade_confirm' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_device_downgrade_confirm',
                        '📱 <b>Уменьшение лимита устройств</b>\n\n'
                        '🔄 Лимит: {old_limit} → <b>{new_limit} {new_limit_word}</b>\n'
                        '{monthly_line}\n'
                        'Понижение бесплатное. Нажмите кнопку ниже, чтобы применить.',
                        'Уменьшение лимита: подтверждение. Переменные: {old_limit}, {new_limit}, {new_limit_word}, {monthly_line}',
                    ),
                )
            if 'text_device_upgrade_payment' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_device_upgrade_payment',
                        '💳 <b>Оплата расширения лимита</b>\n\n'
                        '🔄 Лимит: {old_limit} → <b>{new_limit} {new_limit_word}</b>\n'
                        '💰 К оплате: <b>{price}</b>\n'
                        '\nНажмите кнопку ниже для оплаты:',
                        'Расширение лимита: экран оплаты (кнопка «Перейти к оплате» добавляется автоматически). Переменные: {old_limit}, {new_limit}, {new_limit_word}, {price}',
                    ),
                )
            from src.texts import (
                DEVICE_UPGRADE_REASON_DEFAULTS,
                DEVICE_UPGRADE_REASON_DESCRIPTIONS,
                DEVICE_UPGRADE_REASON_ORDER,
                device_upgrade_reason_setting_key,
            )
            for reason_id in DEVICE_UPGRADE_REASON_ORDER:
                reason_key = device_upgrade_reason_setting_key(reason_id)
                if reason_key not in existing:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (
                            reason_key,
                            DEVICE_UPGRADE_REASON_DEFAULTS[reason_id],
                            f'Расширение лимита: отказ — {DEVICE_UPGRADE_REASON_DESCRIPTIONS[reason_id]}',
                        ),
                    )
            if 'text_traffic_renewal_payment' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_traffic_renewal_payment',
                        '💳 <b>Оплата продления трафика</b>\n\n'
                        '➕ <b>Будет добавлено:</b> {traffic_gb} GB\n'
                        '💰 <b>Стоимость:</b> {price} {currency}\n\n'
                        'Нажмите кнопку оплаты ниже, чтобы перейти к оплате.\n\n'
                        '<blockquote>⏰ Ваш успешный платеж будет обработан до 5 минут</blockquote>',
                        'Докупка трафика: единый экран оплаты для всех провайдеров (кнопка оплаты добавляется автоматически). Переменные: {traffic_gb}, {price}, {currency}, {description}',
                    ),
                )
            if 'text_traffic_renewal_select' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_traffic_renewal_select',
                        '📈 <b>Докупить гигабайты</b>{traffic_info}\n\n'
                        '💳 <b>Выберите тариф:</b>',
                        'Докупка трафика: выбор тарифа. Переменная {traffic_info} — блок текущего трафика (может быть пустым)',
                    ),
                )
            if 'text_traffic_renewal_confirm' not in existing:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'text_traffic_renewal_confirm',
                        '📈 <b>Докупить гигабайты</b>\n\n'
                        '📦 <b>Выбранный тариф:</b> {tariff_name}\n'
                        '➕ <b>Будет добавлено:</b> {tariff_gb} GB\n'
                        '📊 <b>Новый лимит:</b> {new_traffic_limit_gb} GB\n\n'
                        '💰 <b>Стоимость:</b> {price} ₽\n\n'
                        '💳 <b>Выберите способ оплаты:</b>',
                        'Докупка трафика: после выбора тарифа. Переменные: {tariff_name}, {tariff_gb}, {new_traffic_limit_gb}, {price}, {description}',
                    ),
                )
            await async_execute_db(
                "UPDATE settings SET description = ? WHERE key = 'text_traffic_renewal_payment'",
                (
                    'Докупка трафика: единый экран оплаты для всех провайдеров (кнопка оплаты добавляется автоматически). Переменные: {traffic_gb}, {price}, {currency}, {description}',
                ),
            )
            await async_execute_db(
                "UPDATE settings SET description = ? WHERE key = 'text_traffic_renewal_confirm'",
                (
                    'Докупка трафика: после выбора тарифа. Переменные: {tariff_name}, {tariff_gb}, {new_traffic_limit_gb}, {price}, {description}',
                ),
            )
        except Exception:
            pass
        try:
            await async_execute_db(
                "UPDATE settings SET description = ? WHERE key = 'text_REDACTED_CONFIG_VALUE_info'",
                (
                    'Информация об активной подписке. Переменные: '
                    '{status}, {expiry_date}, {limit_ip}, {devices_used}, {traffic}, {sub_link}',
                ),
            )
        except Exception:
            pass
        try:
            from src.text_setting_vars import (
                DEFAULT_TEXT_PROMO_CODE_SUCCESS_GB,
                DEFAULT_TEXT_TRIAL_SUBSCRIPTION,
            )
            await async_execute_db(
                "INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                (
                    'text_promo_code_successgb',
                    DEFAULT_TEXT_PROMO_CODE_SUCCESS_GB,
                    'Промокод с гигабайтами: после активации. Переменные: {code}, {days}, {gb}, {expiry_date}',
                ),
            )
            await async_execute_db(
                "INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                (
                    'text_trial_REDACTED_CONFIG_VALUE',
                    DEFAULT_TEXT_TRIAL_SUBSCRIPTION,
                    'Текст при первом получении пробного периода (вместо приветствия). '
                    'Переменные: {days}, {expiry_date}, {limit_ip}, {devices_used}, {traffic}, {sub_link}',
                ),
            )
            await async_execute_db("DELETE FROM settings WHERE key = 'text_trial_success'")
            await async_execute_db(
                "UPDATE settings SET value = ? WHERE key = 'text_trial_REDACTED_CONFIG_VALUE' "
                "AND value LIKE ?",
                (DEFAULT_TEXT_TRIAL_SUBSCRIPTION, '%Мы активировали для вас пробный доступ%'),
            )
            await async_execute_db(
                "UPDATE settings SET description = ? WHERE key = 'text_trial_REDACTED_CONFIG_VALUE'",
                (
                    'Текст при первом получении пробного периода (вместо приветствия). '
                    'Переменные: {days}, {expiry_date}, {limit_ip}, {devices_used}, {traffic}, {sub_link}',
                ),
            )
        except Exception:
            pass
        try:
            from src.texts import DEFAULT_TEXT_PAYMENT_APP_ONLY, PREVIOUS_DEFAULT_TEXT_PAYMENT_APP_ONLY
            await async_execute_db(
                "UPDATE settings SET value = ? WHERE key = 'text_payment_app_only' AND value = ?",
                (DEFAULT_TEXT_PAYMENT_APP_ONLY, PREVIOUS_DEFAULT_TEXT_PAYMENT_APP_ONLY),
            )
            await async_execute_db(
                "INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                (
                    'text_payment_app_only',
                    DEFAULT_TEXT_PAYMENT_APP_ONLY,
                    'Экран «Продлить подписку», когда включена «Оплата только через приложение» '
                    '(Методы оплаты). Подпись к картинке — до 1024 символов, HTML.',
                ),
            )
        except Exception:
            pass
        settings_rows = await async_query_db("SELECT key, value, description FROM settings ORDER BY key")
        # Группы только под ТЕКСТЫ (text_*) и тексты «защиты от ботов».
        # Тексты кнопок (btn_*) теперь живут в /settings/buttons и здесь не показываются.
        grouped_settings = {
            "👋 Приветствие и подписка": [],
            "🔔 Уведомления": [],
            "💳 Оплата и продление": [],
            "🎟️ Промокоды": [],
            "👥 Реферальная программа": [],
            "💠 Партнёрская программа": [],
            "📘 О сервисе и инструкции": [],
            "💬 Поддержка": [],
            "🌐 Личный кабинет": [],
            "📱 Мои устройства": [],
            "📱 Расширение лимита устройств": [],
            "📈 Докупка трафика": [],
            "🤖 Защита от ботов": [],
        }
        notification_text_keys = (
            'text_REDACTED_CONFIG_VALUE_expiring',
            'text_REDACTED_CONFIG_VALUE_expired',
            'text_return_discount',
            'text_remnawave_traffic_exhausted',
            'text_remnawave_traffic_trial',
            'text_REDACTED_CONFIG_VALUE_revoke',
        )
        notification_text_order = {k: i for i, k in enumerate(notification_text_keys)}
        partner_text_keys = (
            'text_partner_program',
            'text_partner_withdraw',
        )
        partner_text_order = {k: i for i, k in enumerate(partner_text_keys)}
        from src.texts import MY_DEVICES_TEXT_KEYS
        my_devices_text_order = {k: i for i, k in enumerate(MY_DEVICES_TEXT_KEYS)}
        cabinet_text_keys = (
            'text_website_cabinet_no_email',
            'text_website_cabinet_active',
            'text_website_cabinet_expired',
        )
        cabinet_text_order = {k: i for i, k in enumerate(cabinet_text_keys)}
        from src.texts import (
            DEVICE_UPGRADE_REASON_DEFAULTS,
            DEVICE_UPGRADE_REASON_DESCRIPTIONS,
            DEVICE_UPGRADE_REASON_ORDER,
            device_upgrade_reason_setting_key,
        )
        device_upgrade_text_keys = (
            'text_device_upgrade_select',
            'text_device_upgrade_confirm',
            'text_device_upgrade_payment',
            'text_device_downgrade_confirm',
            *(device_upgrade_reason_setting_key(rid) for rid in DEVICE_UPGRADE_REASON_ORDER),
        )
        device_upgrade_text_order = {k: i for i, k in enumerate(device_upgrade_text_keys)}
        traffic_renewal_text_keys = (
            'text_traffic_renewal_select',
            'text_traffic_renewal_confirm',
            'text_traffic_renewal_payment',
        )
        traffic_renewal_text_order = {k: i for i, k in enumerate(traffic_renewal_text_keys)}
        for setting in settings_rows:
            key = setting['key']
            if key.startswith('btn_'):
                continue
            if key.startswith('bot_protection_') and key.endswith('_text'):
                grouped_settings["🤖 Защита от ботов"].append(setting)
                continue
            if not key.startswith('text_'):
                continue
            if key in notification_text_keys:
                grouped_settings["🔔 Уведомления"].append(setting)
            elif (key.startswith('text_welcome') or key.startswith('text_sub') or key.startswith('text_no_active')
                    or key in ('text_REDACTED_CONFIG_VALUE_expired_main', 'text_trial_REDACTED_CONFIG_VALUE')):
                grouped_settings["👋 Приветствие и подписка"].append(setting)
            elif key.startswith('text_payment') and key != 'text_payment_prompt':
                grouped_settings["💳 Оплата и продление"].append(setting)
            elif key.startswith('text_promo'):
                grouped_settings["🎟️ Промокоды"].append(setting)
            elif key in ('text_referral_program', 'text_ref_bonus_on_join',
                         'text_ref_bonus_on_payment', 'text_referral_share'):
                grouped_settings["👥 Реферальная программа"].append(setting)
            elif key in partner_text_keys:
                grouped_settings["💠 Партнёрская программа"].append(setting)
            elif key in cabinet_text_keys:
                grouped_settings["🌐 Личный кабинет"].append(setting)
            elif key in MY_DEVICES_TEXT_KEYS:
                grouped_settings["📱 Мои устройства"].append(setting)
            elif key in device_upgrade_text_keys:
                grouped_settings["📱 Расширение лимита устройств"].append(setting)
            elif key in traffic_renewal_text_keys:
                grouped_settings["📈 Докупка трафика"].append(setting)
            elif key in ('text_support',):
                grouped_settings["💬 Поддержка"].append(setting)
            elif key.startswith('text_about'):
                grouped_settings["📘 О сервисе и инструкции"].append(setting)
        grouped_settings["🔔 Уведомления"].sort(
            key=lambda s: notification_text_order.get(s['key'], 99)
        )
        grouped_settings["💠 Партнёрская программа"].sort(
            key=lambda s: partner_text_order.get(s['key'], 99)
        )
        grouped_settings["🌐 Личный кабинет"].sort(
            key=lambda s: cabinet_text_order.get(s['key'], 99)
        )
        grouped_settings["📱 Мои устройства"].sort(
            key=lambda s: my_devices_text_order.get(s['key'], 99)
        )
        grouped_settings["📱 Расширение лимита устройств"].sort(
            key=lambda s: device_upgrade_text_order.get(s['key'], 99)
        )
        grouped_settings["📈 Докупка трафика"].sort(
            key=lambda s: traffic_renewal_text_order.get(s['key'], 99)
        )
        from src.text_setting_vars import all_text_setting_variables_for_admin
        text_setting_variables = all_text_setting_variables_for_admin()
        return await render_template(
            'settings_texts.html',
            grouped_settings=grouped_settings,
            text_setting_variables=text_setting_variables,
        )

    @admin_bp_instance.route('/settings/texts/update', methods=['POST'])
    async def settings_texts_update():
        from web_admin.async_db import async_execute_db
        try:
            if request.is_json:
                payload = await request.get_json(force=True)
                key = (payload.get('key') or '').strip()
                value = payload.get('value') or ''
            else:
                form = await request.form
                key = (form.get('key') or '').strip()
                value = form.get('value') or ''
            if not key:
                return jsonify({'ok': False, 'error': 'empty_key'}), 400
            if key in SETTING_ENV_LOCKED_KEYS:
                return jsonify({'ok': False, 'error': 'env_only'}), 400
            if key == 'btn_menu_my_REDACTED_CONFIG_VALUE':
                value = (value or '')[:12]
            if is_html_text_setting_key(key):
                ok, msgs = validate_telegram_html(value or '')
                if not ok:
                    return jsonify({
                        'ok': False,
                        'error': 'validation_failed',
                        'messages': msgs,
                    }), 400
            await async_execute_db("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            
            # Перезагружаем кэш настроек после сохранения
            try:
                await app_conf.load_settings()
            except Exception as e:
                current_app.logger.error(f"Ошибка перезагрузки кэша настроек: {e}")
            
            # Отправляем команду боту на перезагрузку настроек (только локально)
            try:
                bot_api_url = 'REDACTED_CONFIG_VALUE/api/reload-settings'
                async with httpx.AsyncClient(timeout=5.0) as client:
                    response = await client.post(bot_api_url)
                    if response.status_code == 200:
                        current_app.logger.info("Настройки бота успешно перезагружены через API")
                    else:
                        current_app.logger.warning(f"Не удалось перезагрузить настройки бота: HTTP {response.status_code}")
            except Exception as e:
                current_app.logger.warning(f"Ошибка при вызове API перезагрузки настроек бота: {e}")
            
            return jsonify({'ok': True})
        except Exception as e:
            current_app.logger.error(f"settings_texts_update error: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    # ─── Конфиг страницы подписки (subpage) ─────────────────────────────────

    @admin_bp_instance.route('/settings/subpage', methods=['GET'])
    async def settings_subpage():
        """Управление настройками subpage (страница подписки).

        Раньше всё хранилось только в `.env` subpage. Теперь — JSON в settings,
        откуда subpage может его подтянуть через xuiweb endpoint
        `/api/settings/info` при старте, если в .env бота включён флаг
        `api_custom_settings=true`. На .env остаётся фолбэк для пустых полей
        и для случая, когда API недоступен.

        Шаблон отрисовывает 5 табов:
          - Основная информация (PROJECT_NAME, SUPPORT_URL, и т.п.)
          - Примечания (тексты для subpage и xuiweb)
          - Ссылки приложений (Happ × 6 + INCY × 6)
          - HTTP-заголовки RESP_HEADER_* (динамическая таблица ключ/значение)
          - Info клиент (/sub/{uuid}/info)
        """
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.core.subpage_config import (
            load_config, ALLOWED_THEMES, KNOWN_APP_USER_AGENTS, LINK_KEYS,
            APP_PROFILE_UI, APP_PROFILE_FIELD_LABELS,
        )
        from web_admin.async_db import async_query_db
        cfg = await load_config()
        # hwid_limit_enabled живёт отдельным ключом в settings (его читает xuiweb
        # при каждом запросе подписки, поэтому он не попадает в subpage_config
        # — туда уезжает только то, что нужно непосредственно subpage'у).
        hwid_limit_row = await async_query_db(
            "SELECT value FROM settings WHERE key = 'hwid_limit_enabled'", (), one=True
        )
        hwid_limit_enabled = (hwid_limit_row['value'] if hwid_limit_row else '0') == '1'
        sub_page_row = await async_query_db(
            "SELECT value FROM settings WHERE key = 'sub_page_url'", (), one=True
        )
        sub_page_url = str(sub_page_row['value'] if sub_page_row else '').strip().rstrip('/')
        # Группируем ссылки по семействам, чтобы шаблону было удобно рисовать.
        link_groups = [
            ('Happ', [
                ('LINK_IOS',         'iOS (App Store, RU)',  'apple'),
                ('LINK_IOS_GLOBAL',  'iOS (App Store, Global)', 'apple'),
                ('LINK_ANDROID',     'Android (Google Play)', 'smartphone'),
                ('LINK_ANDROID_APK', 'Android (APK)',         'package'),
                ('LINK_WINDOWS',     'Windows',               'monitor'),
                ('LINK_MAC',         'macOS',                 'laptop'),
                ('LINK_LINUX',       'Linux',                 'terminal'),
            ]),
            ('INCY', [
                ('LINK_INCY_IOS',         'iOS (App Store)',      'apple'),
                ('LINK_INCY_ANDROID',     'Android (Google Play)', 'smartphone'),
                ('LINK_INCY_ANDROID_APK', 'Android (APK)',         'package'),
                ('LINK_INCY_WINDOWS',     'Windows',               'monitor'),
                ('LINK_INCY_MAC',         'macOS',                 'laptop'),
                ('LINK_INCY_LINUX',       'Linux',                 'terminal'),
            ]),
        ]
        return await render_template(
            'settings_subpage.html',
            cfg=cfg,
            allowed_themes=ALLOWED_THEMES,
            known_uas=KNOWN_APP_USER_AGENTS,
            link_groups=link_groups,
            hwid_limit_enabled=hwid_limit_enabled,
            sub_page_url=sub_page_url,
            app_profile_ui=APP_PROFILE_UI,
            app_profile_field_labels=APP_PROFILE_FIELD_LABELS,
        )

    @admin_bp_instance.route('/settings/subpage/save', methods=['POST'])
    async def settings_subpage_save():
        """Принимает полный JSON конфига от страницы и сохраняет одним
        ключом в settings. Возвращает финальный (валидированный) конфиг.
        """
        from web_admin.run import current_user
        if not current_user.is_admin:
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        from web_admin.core.subpage_config import save_config
        from web_admin.async_db import async_execute_db
        try:
            payload = await request.get_json(force=True) or {}
        except Exception as e:
            return jsonify({'ok': False, 'error': f'bad_json: {e}'}), 400
        try:
            cfg_in = payload.get('cfg') if isinstance(payload.get('cfg'), dict) else payload
            cfg = await save_config(cfg_in)
            # Отдельный ключ hwid_limit_enabled (живёт вне subpage_config — его
            # читает xuiweb на каждый запрос). Принимаем bool/'1'/'0'.
            if 'hwid_limit_enabled' in payload:
                raw = payload.get('hwid_limit_enabled')
                value = '1' if (raw is True or raw == 1 or str(raw).strip() in ('1', 'true', 'True')) else '0'
                await async_execute_db(
                    "INSERT OR REPLACE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (
                        'hwid_limit_enabled',
                        value,
                        'Включить лимит устройств по HWID (только SUBPAGE)',
                    ),
                )
            return jsonify({'ok': True, 'cfg': cfg})
        except Exception as e:
            current_app.logger.error(f"settings_subpage_save error: {e}", exc_info=True)
            return jsonify({'ok': False, 'error': str(e)}), 500

    # ─── Настройки веб-кабинета (website) ───────────────────────────────────

    @admin_bp_instance.route('/settings/website-cabinet', methods=['GET'])
    async def settings_website_cabinet():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.core.website_cabinet_config import (
            load_config, POPULAR_DOMAIN_PRESETS, APP_LINK_FIELDS, BUILTIN_APP_IDS, MAX_APPS,
        )
        from web_admin.async_db import async_query_db
        cfg = await load_config()
        website_url = ''
        try:
            row = await async_query_db(
                "SELECT value FROM settings WHERE key = ?", ('website_url',), one=True,
            )
            website_url = (row.get('value') if row else '') or ''
        except Exception:
            website_url = ''
        website_url = str(website_url).strip().rstrip('/')
        if not website_url:
            import os
            website_url = os.getenv('SITE_URL', '').strip().rstrip('/')
        website_static_base = (website_url + '/static/') if website_url else '/static/'
        return await render_template(
            'settings_website_cabinet.html',
            cfg=cfg,
            domain_presets=POPULAR_DOMAIN_PRESETS,
            app_link_fields=APP_LINK_FIELDS,
            builtin_app_ids=BUILTIN_APP_IDS,
            max_apps=MAX_APPS,
            website_static_base=website_static_base,
            app_icon_happ=url_for('admin.admin_static', filename='play/happ.svg'),
            app_icon_incy=url_for('admin.admin_static', filename='play/incy.svg'),
        )

    @admin_bp_instance.route('/settings/website-cabinet/save', methods=['POST'])
    async def settings_website_cabinet_save():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        from web_admin.core.website_cabinet_config import save_config
        try:
            payload = await request.get_json(force=True) or {}
        except Exception as e:
            return jsonify({'ok': False, 'error': f'bad_json: {e}'}), 400
        try:
            cfg_in = payload.get('cfg') if isinstance(payload.get('cfg'), dict) else payload
            cfg = await save_config(cfg_in)
            return jsonify({'ok': True, 'cfg': cfg})
        except Exception as e:
            current_app.logger.error(f"settings_website_cabinet_save error: {e}", exc_info=True)
            return jsonify({'ok': False, 'error': str(e)}), 500

    # ─── Стилизация inline-кнопок (text/style/icon/kind из реестра) ─────────

    @admin_bp_instance.route('/settings/buttons', methods=['GET'])
    async def settings_buttons():
        """Страница управления текстом, стилями, premium-эмодзи и режимом
        открытия (url/webapp) inline-кнопок бота.

        В settings хранятся:
          - `<key>`             — текст кнопки;
          - `<key>__style`      — стиль ('' | primary | success | danger);
          - `<key>__icon`       — icon_custom_emoji_id (Premium custom emoji);
          - `<key>__kind`       — режим открытия (url|webapp), только для kind-aware кнопок;
          - `group_<gid>_enabled` — тумблер всей группы (опционально, см. GROUP_TOGGLE_KEYS).
        """
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.async_db import async_query_db, async_execute_db
        from button_registry import (
            BUTTON_REGISTRY, BUTTON_GROUPS, ALLOWED_STYLES, ALLOWED_KINDS,
            KIND_AWARE_KEYS, GROUP_TOGGLE_KEYS,
            style_meta_keys, kind_key, group_enabled_key, is_kind_aware,
            enabled_key, has_per_button_toggle,
            MAIN_MENU_LAYOUT_SETTING, parse_main_menu_layout,
            MAIN_MENU_LAYOUT_KEYS, DEFAULT_MAIN_MENU_LAYOUT,
        )

        # Подтянем все нужные ключи разом
        keys: list[str] = []
        for b in BUTTON_REGISTRY:
            keys.append(b['key'])
            sk, ik = style_meta_keys(b['key'])
            keys.extend([sk, ik])
            if is_kind_aware(b['key']):
                keys.append(kind_key(b['key']))
            if has_per_button_toggle(b['key']):
                keys.append(enabled_key(b['key']))
        # Тумблеры групп
        for gk in GROUP_TOGGLE_KEYS.values():
            keys.append(gk)
        placeholders = ','.join(['?'] * len(keys))
        rows = await async_query_db(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            keys,
        )
        cur = {r['key']: (r['value'] or '') for r in (rows or [])}

        # Лениво сидируем недостающие ключи дефолтами реестра.
        try:
            seeded = 0
            for b in BUTTON_REGISTRY:
                key = b['key']
                sk, ik = style_meta_keys(key)
                if key not in cur:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (key, b.get('default_text', ''), f"Текст кнопки: {b.get('label', key)}"),
                    )
                    cur[key] = b.get('default_text', '')
                    seeded += 1
                if sk not in cur:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (sk, b.get('default_style', '') or '', f"Стиль кнопки: {b.get('label', key)}"),
                    )
                    cur[sk] = b.get('default_style', '') or ''
                    seeded += 1
                if ik not in cur:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (ik, b.get('default_icon', '') or '', f"icon_custom_emoji_id: {b.get('label', key)}"),
                    )
                    cur[ik] = b.get('default_icon', '') or ''
                    seeded += 1
                if is_kind_aware(key):
                    kk = kind_key(key)
                    if kk not in cur:
                        await async_execute_db(
                            "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                            (kk, b.get('default_kind', '') or '',
                             f"Режим открытия (url|webapp): {b.get('label', key)}"),
                        )
                        cur[kk] = b.get('default_kind', '') or ''
                        seeded += 1
                if has_per_button_toggle(key):
                    ek = enabled_key(key)
                    if ek not in cur:
                        await async_execute_db(
                            "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                            (ek, '1', f"Видимость кнопки: {b.get('label', key)}"),
                        )
                        cur[ek] = '1'
                        seeded += 1
            for gid, gk in GROUP_TOGGLE_KEYS.items():
                if gk not in cur:
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (gk, '1', f"Группа кнопок ({gid}) включена/выключена"),
                    )
                    cur[gk] = '1'
                    seeded += 1
            if seeded:
                current_app.logger.info(f"[BUTTONS] Засидировано {seeded} ключ(ей) в settings")
                try:
                    await app_conf.load_settings()
                except Exception:
                    pass
        except Exception as e:
            current_app.logger.warning(f"[BUTTONS] Ошибка авто-сида: {e}")

        # Группируем кнопки для UI.
        groups: dict[str, dict] = {
            gid: {
                'id': gid, 'title': gtitle, 'buttons': [],
                'toggle_key': GROUP_TOGGLE_KEYS.get(gid),
                'enabled': True if not GROUP_TOGGLE_KEYS.get(gid)
                                else str(cur.get(GROUP_TOGGLE_KEYS[gid], '1')) != '0',
            }
            for gid, gtitle in BUTTON_GROUPS
        }
        for b in BUTTON_REGISTRY:
            key = b['key']
            sk, ik = style_meta_keys(key)
            kk = kind_key(key) if is_kind_aware(key) else None
            ek = enabled_key(key) if has_per_button_toggle(key) else None
            item = {
                'key': key,
                'label': b.get('label', key),
                'text': cur.get(key, b.get('default_text', '')),
                'style': (cur.get(sk, '') or '').strip().lower(),
                'icon': (cur.get(ik, '') or '').strip(),
                'kind': (cur.get(kk, '') or '').strip().lower() if kk else '',
                'default_text': b.get('default_text', ''),
                'default_style': b.get('default_style', '') or '',
                'default_icon': b.get('default_icon', '') or '',
                'default_kind': b.get('default_kind', '') or '',
                'kind_aware': bool(kk),
                'has_toggle': bool(ek),
                'enabled': True if not ek else str(cur.get(ek, '1')) != '0',
                'template_vars': b.get('template_vars') or [],
                'preview_sample': b.get('preview_sample') or {},
            }
            grp = groups.get(b.get('group'))
            if grp is not None:
                grp['buttons'].append(item)

        groups_list = [g for g in groups.values() if g['buttons']]

        layout_labels = {
            b['key']: b.get('label', b['key'])
            for b in BUTTON_REGISTRY if b['key'] in MAIN_MENU_LAYOUT_KEYS
        }
        _conditional_layout_keys = frozenset({
            'btn_connect2',
            'btn_traffic_renewal', 'btn_device_upgrade',
            'btn_bot_custom_url', 'btn_bot_channel',
            'btn_website_access', 'btn_my_devices',
        })
        layout_button_meta = {}
        for b in BUTTON_REGISTRY:
            key = b['key']
            if key not in MAIN_MENU_LAYOUT_KEYS:
                continue
            sk, _ = style_meta_keys(key)
            layout_button_meta[key] = {
                'label': b.get('label', key),
                'text': cur.get(key, b.get('default_text', '')),
                'style': (cur.get(sk, '') or '').strip().lower(),
                'conditional': key in _conditional_layout_keys,
            }
        layout_row = await async_query_db(
            "SELECT value FROM settings WHERE key = ?", (MAIN_MENU_LAYOUT_SETTING,), one=True,
        )
        main_menu_layout = parse_main_menu_layout(
            (layout_row.get('value') if layout_row else '') or '',
        )

        return await render_template(
            'settings_buttons.html',
            groups=groups_list,
            allowed_styles=ALLOWED_STYLES,
            allowed_kinds=ALLOWED_KINDS,
            main_menu_layout=main_menu_layout,
            layout_labels=layout_labels,
            layout_button_meta=layout_button_meta,
            default_main_menu_layout=DEFAULT_MAIN_MENU_LAYOUT,
        )

    @admin_bp_instance.route('/settings/buttons/save', methods=['POST'])
    async def settings_buttons_save():
        """Bulk-сохранение для страницы «Стиль кнопок».

        Формат JSON:
        {
          "items": [
            {"key":"btn_xxx", "text":"...", "style":"...", "icon":"...", "kind":"url|webapp"},
            ...
          ],
          "groups": {"connect": true, ...}
        }

        Все поля опциональны — пишутся только переданные ключи.
        """
        from web_admin.run import current_user
        if not current_user.is_admin:
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        from web_admin.async_db import async_execute_db
        from button_registry import (
            BUTTON_REGISTRY_MAP, ALLOWED_STYLES, ALLOWED_KINDS,
            GROUP_TOGGLE_KEYS,
            style_meta_keys, kind_key, is_kind_aware,
            enabled_key, has_per_button_toggle,
            MAIN_MENU_LAYOUT_SETTING, parse_main_menu_layout,
        )
        import json as _json
        try:
            payload = await request.get_json(force=True, silent=True) or {}
            items = payload.get('items') or []
            grp_toggles = payload.get('groups') or {}
            layout = payload.get('layout')
            if not isinstance(items, list) or not isinstance(grp_toggles, dict):
                return jsonify({'ok': False, 'error': 'bad_payload'}), 400

            updated = 0
            if layout is not None:
                validated_layout = parse_main_menu_layout(layout)
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (
                        MAIN_MENU_LAYOUT_SETTING,
                        _json.dumps(validated_layout, ensure_ascii=False),
                        'Раскладка главного меню бота (JSON: массив рядов с ключами кнопок)',
                    ),
                )
                updated += 1
            for it in items:
                if not isinstance(it, dict):
                    continue
                key = (it.get('key') or '').strip()
                if not key or key not in BUTTON_REGISTRY_MAP:
                    continue
                label = BUTTON_REGISTRY_MAP[key].get('label', key)
                sk, ik = style_meta_keys(key)

                # text (если передан)
                if 'text' in it:
                    text = (it.get('text') or '')
                    # Защита от слишком длинного текста (Telegram лимит ~64 символа,
                    # с запасом — 96).
                    text = text[:96]
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, text, f"Текст кнопки: {label}"),
                    )

                # style
                if 'style' in it:
                    style = (it.get('style') or '').strip().lower()
                    if style not in ALLOWED_STYLES:
                        style = ''
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (sk, style, f"Стиль кнопки: {label}"),
                    )

                # icon (только цифры)
                if 'icon' in it:
                    icon = (it.get('icon') or '').strip()
                    if icon and not icon.isdigit():
                        icon = ''.join(ch for ch in icon if ch.isdigit())
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (ik, icon, f"icon_custom_emoji_id: {label}"),
                    )

                # kind (только для kind-aware кнопок)
                if 'kind' in it and is_kind_aware(key):
                    kind = (it.get('kind') or '').strip().lower()
                    if kind not in ALLOWED_KINDS:
                        kind = (BUTTON_REGISTRY_MAP[key].get('default_kind') or 'url')
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (kind_key(key), kind,
                         f"Режим открытия (url|webapp): {label}"),
                    )

                # enabled — персональный тумблер видимости
                if 'enabled' in it and has_per_button_toggle(key):
                    en_val = '1' if bool(it.get('enabled')) else '0'
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (enabled_key(key), en_val,
                         f"Видимость кнопки: {label}"),
                    )

                updated += 1

            # Тумблеры групп
            for gid, enabled in grp_toggles.items():
                gk = GROUP_TOGGLE_KEYS.get(gid)
                if not gk:
                    continue
                val = '1' if bool(enabled) else '0'
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (gk, val, f"Группа кнопок ({gid}) включена/выключена"),
                )

            # Перезагружаем кэш бота
            try:
                await app_conf.load_settings()
            except Exception as e:
                current_app.logger.warning(f"[BUTTONS] reload settings: {e}")
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post('REDACTED_CONFIG_VALUE/api/reload-settings')
            except Exception:
                pass

            return jsonify({'ok': True, 'updated': updated})
        except Exception as e:
            current_app.logger.error(f"settings_buttons_save error: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/settings/buttons/reset', methods=['POST'])
    async def settings_buttons_reset():
        """Сброс к дефолтам реестра.

        Параметры (JSON): {"key": "..."} — сбросить одну, или {} — сбросить все.
        """
        from web_admin.run import current_user
        if not current_user.is_admin:
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        from web_admin.async_db import async_execute_db
        from button_registry import (
            BUTTON_REGISTRY, BUTTON_REGISTRY_MAP,
            style_meta_keys, kind_key, is_kind_aware,
            enabled_key, has_per_button_toggle,
        )
        try:
            payload = await request.get_json(force=True, silent=True) or {}
            target_key = (payload.get('key') or '').strip()
            targets = (
                [BUTTON_REGISTRY_MAP[target_key]]
                if target_key and target_key in BUTTON_REGISTRY_MAP
                else BUTTON_REGISTRY
            )
            for b in targets:
                key = b['key']
                label = b.get('label', key)
                sk, ik = style_meta_keys(key)
                # Текст кнопки тоже возвращаем к дефолту
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, b.get('default_text', '') or '',
                     f"Текст кнопки: {label}"),
                )
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (sk, b.get('default_style', '') or '',
                     f"Стиль кнопки: {label}"),
                )
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (ik, b.get('default_icon', '') or '',
                     f"icon_custom_emoji_id: {label}"),
                )
                if is_kind_aware(key):
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (kind_key(key), b.get('default_kind', '') or '',
                         f"Режим открытия (url|webapp): {label}"),
                    )
                if has_per_button_toggle(key):
                    await async_execute_db(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (enabled_key(key), '1', f"Видимость кнопки: {label}"),
                    )
            try:
                await app_conf.load_settings()
            except Exception:
                pass
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post('REDACTED_CONFIG_VALUE/api/reload-settings')
            except Exception:
                pass
            return jsonify({'ok': True, 'reset': len(targets)})
        except Exception as e:
            current_app.logger.error(f"settings_buttons_reset error: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/settings/buttons/export', methods=['GET'])
    async def settings_buttons_export():
        """Скачать JSON только стилей/текстов кнопок (реестр + раскладка + тумблеры)."""
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.async_db import async_query_db
        from button_registry import (
            BUTTON_REGISTRY, GROUP_TOGGLE_KEYS,
            style_meta_keys, kind_key, is_kind_aware,
            enabled_key, has_per_button_toggle,
            MAIN_MENU_LAYOUT_SETTING, parse_main_menu_layout,
        )
        from db_helpers import utc_now_iso

        keys = _button_settings_key_list()
        placeholders = ','.join(['?'] * len(keys))
        rows = await async_query_db(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            tuple(keys),
        )
        cur = {r['key']: (r['value'] or '') for r in (rows or [])}

        items = []
        for b in BUTTON_REGISTRY:
            key = b['key']
            sk, ik = style_meta_keys(key)
            item = {
                'key': key,
                'text': cur.get(key, b.get('default_text', '')),
                'style': (cur.get(sk, '') or '').strip().lower(),
                'icon': (cur.get(ik, '') or '').strip(),
            }
            if is_kind_aware(key):
                item['kind'] = (cur.get(kind_key(key), '') or '').strip().lower()
            if has_per_button_toggle(key):
                item['enabled'] = str(cur.get(enabled_key(key), '1')) != '0'
            items.append(item)

        groups = {
            gid: str(cur.get(gk, '1')) != '0'
            for gid, gk in GROUP_TOGGLE_KEYS.items()
        }
        layout = parse_main_menu_layout(cur.get(MAIN_MENU_LAYOUT_SETTING, ''))

        payload = {
            'format': _BUTTONS_EXPORT_FORMAT,
            'version': _BUTTONS_EXPORT_VERSION,
            'exported_at': utc_now_iso(),
            'items': items,
            'groups': groups,
            'layout': layout,
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        ts = utc_now_iso().replace(':', '').replace(' ', 'T')[:15]
        return Response(
            body,
            mimetype='application/json; charset=utf-8',
            headers={
                'Content-Disposition': f'attachment; filename="buttons_{ts}.json"',
                'X-Content-Type-Options': 'nosniff',
            },
        )

    @admin_bp_instance.route('/settings/buttons/import', methods=['POST'])
    async def settings_buttons_import():
        """Импорт JSON экспорта кнопок. Пишет только allowlist-ключи реестра."""
        from web_admin.run import current_user
        if not current_user.is_admin:
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        from button_registry import (
            BUTTON_REGISTRY, BUTTON_REGISTRY_MAP, ALLOWED_STYLES, ALLOWED_KINDS,
            GROUP_TOGGLE_KEYS,
            style_meta_keys, kind_key, is_kind_aware,
            enabled_key, has_per_button_toggle,
            MAIN_MENU_LAYOUT_SETTING, parse_main_menu_layout,
        )

        raw = b''
        try:
            files = await request.files
            uploaded = files.get('file') if files else None
            if uploaded is not None and (uploaded.filename or '').strip():
                raw = uploaded.read() or b''
            if not raw:
                raw = await request.get_data(cache=False) or b''
        except Exception:
            raw = b''

        if not raw:
            return jsonify({'ok': False, 'error': 'empty_file'}), 400
        if len(raw) > _BUTTONS_IMPORT_MAX_BYTES:
            return jsonify({'ok': False, 'error': 'too_large'}), 413

        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            return jsonify({'ok': False, 'error': 'not_utf8'}), 400
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return jsonify({'ok': False, 'error': 'invalid_json'}), 400
        if not isinstance(payload, dict):
            return jsonify({'ok': False, 'error': 'invalid_json'}), 400
        fmt = payload.get('format')
        if fmt not in (_BUTTONS_EXPORT_FORMAT, _BUTTONS_EXPORT_FORMAT_LEGACY):
            return jsonify({'ok': False, 'error': 'wrong_format'}), 400
        try:
            ver = int(payload.get('version') or 0)
        except (TypeError, ValueError):
            ver = 0
        if ver != _BUTTONS_EXPORT_VERSION:
            return jsonify({'ok': False, 'error': 'unsupported_version'}), 400

        items = payload.get('items')
        grp_toggles = payload.get('groups')
        layout = payload.get('layout')
        if items is None:
            items = []
        if not isinstance(items, list):
            return jsonify({'ok': False, 'error': 'bad_items'}), 400
        if len(items) > len(BUTTON_REGISTRY) * 2:
            return jsonify({'ok': False, 'error': 'too_many_items'}), 400
        if grp_toggles is not None and not isinstance(grp_toggles, dict):
            return jsonify({'ok': False, 'error': 'bad_groups'}), 400

        applied = 0
        skipped = 0
        try:
            for it in items:
                if not isinstance(it, dict):
                    skipped += 1
                    continue
                raw_key = it.get('key')
                if not isinstance(raw_key, str):
                    skipped += 1
                    continue
                key = raw_key.strip()
                if not _BTN_KEY_RE.fullmatch(key) or key not in BUTTON_REGISTRY_MAP:
                    skipped += 1
                    continue
                label = BUTTON_REGISTRY_MAP[key].get('label', key)
                sk, ik = style_meta_keys(key)

                if 'text' in it:
                    text_val = it.get('text')
                    if not isinstance(text_val, str):
                        text_val = '' if text_val is None else str(text_val)
                    await _upsert_button_setting(
                        key, text_val[:_BUTTONS_TEXT_MAX], f"Текст кнопки: {label}",
                    )
                if 'style' in it:
                    style = (str(it.get('style') or '')).strip().lower()
                    if style not in ALLOWED_STYLES:
                        style = ''
                    await _upsert_button_setting(
                        sk, style, f"Стиль кнопки: {label}",
                    )
                if 'icon' in it:
                    icon = str(it.get('icon') or '')
                    icon = ''.join(ch for ch in icon if ch.isdigit())[:_BUTTONS_ICON_MAX]
                    await _upsert_button_setting(
                        ik, icon, f"icon_custom_emoji_id: {label}",
                    )
                if 'kind' in it and is_kind_aware(key):
                    kind = (str(it.get('kind') or '')).strip().lower()
                    if kind not in ALLOWED_KINDS:
                        kind = (BUTTON_REGISTRY_MAP[key].get('default_kind') or 'url')
                    await _upsert_button_setting(
                        kind_key(key), kind, f"Режим открытия (url|webapp): {label}",
                    )
                if 'enabled' in it and has_per_button_toggle(key):
                    en_val = '1' if bool(it.get('enabled')) else '0'
                    await _upsert_button_setting(
                        enabled_key(key), en_val, f"Видимость кнопки: {label}",
                    )
                applied += 1

            if isinstance(grp_toggles, dict):
                for gid, enabled in grp_toggles.items():
                    if not isinstance(gid, str):
                        skipped += 1
                        continue
                    gk = GROUP_TOGGLE_KEYS.get(gid)
                    if not gk:
                        skipped += 1
                        continue
                    val = '1' if bool(enabled) else '0'
                    await _upsert_button_setting(
                        gk, val, f"Группа кнопок ({gid}) включена/выключена",
                    )
                    applied += 1

            if layout is not None:
                validated_layout = parse_main_menu_layout(layout)
                await _upsert_button_setting(
                    MAIN_MENU_LAYOUT_SETTING,
                    json.dumps(validated_layout, ensure_ascii=False),
                    'Раскладка главного меню бота (JSON: массив рядов с ключами кнопок)',
                )
                applied += 1

            await _reload_buttons_cache()
            try:
                from web_admin.core.admin_action_log import log_admin_action
                await log_admin_action(
                    action_type='buttons_import',
                    target_type='settings',
                    target_id='buttons',
                    summary=f'Импорт стилей кнопок: применено {applied}, пропущено {skipped}',
                    details={'applied': applied, 'skipped': skipped},
                )
            except Exception:
                pass
            return jsonify({'ok': True, 'applied': applied, 'skipped': skipped})
        except Exception as e:
            current_app.logger.error(f"settings_buttons_import error: {e}", exc_info=True)
            return jsonify({'ok': False, 'error': 'import_failed'}), 500


    # ── 3X-UI удалён: legacy-маршруты → Remnawave ───────────────────────────

    def _gone_3xui_json():
        return jsonify({'success': False, 'error': '3X-UI удалён из проекта'}), 410

    @admin_bp_instance.route('/settings/inbound-templates', methods=['GET', 'POST'])
    async def settings_inbound_templates():
        await flash('Раздел 3X-UI удалён. Управляйте нодами в Remnawave.', 'info')
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/api/inbound-templates/generate-keys', methods=['POST'])
    async def api_generate_reality_keys():
        return _gone_3xui_json()

    @admin_bp_instance.route('/settings/servers', methods=['GET', 'POST'])
    async def settings_servers():
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/xray_json', methods=['GET'])
    async def settings_xray_json():
        return redirect(url_for('admin.remnawave_settings'))

    @admin_bp_instance.route('/settings/xray_json/save', methods=['POST'])
    async def settings_xray_json_save():
        return redirect(url_for('admin.remnawave_settings'))

    @admin_bp_instance.route('/api/xray_json/generate_from_servers', methods=['GET'])
    async def xray_json_generate_from_servers():
        return _gone_3xui_json()

    @admin_bp_instance.route('/settings/servers/<int:server_id>/xray_restart_panel', methods=['POST'])
    async def settings_server_xray_restart_panel(server_id: int):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/<int:server_id>/delete_disabled', methods=['POST'])
    async def settings_server_delete_disabled(server_id: int):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/<int:server_id>/archive', methods=['POST'])
    async def settings_server_archive(server_id: int):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/archive/<int:server_id>/restore', methods=['POST'])
    async def settings_server_restore(server_id: int):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/archive/<int:server_id>/delete', methods=['POST'])
    async def settings_server_archive_delete(server_id: int):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/archive/edit/<int:server_id>', methods=['GET', 'POST'])
    async def edit_archive_server(server_id: int):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/api/servers/archive/check_alive', methods=['POST', 'GET'])
    async def api_archive_check_alive():
        return _gone_3xui_json()

    @admin_bp_instance.route('/settings/servers/edit/<int:server_id>', methods=['GET', 'POST'])
    async def edit_server(server_id):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/add', methods=['GET', 'POST'])
    async def add_server():
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/api/servers/location-add-status/<int:server_id>', methods=['GET'])
    async def api_location_add_status(server_id):
        return _gone_3xui_json()

    @admin_bp_instance.route('/api/servers/<int:server_id>/sync', methods=['POST'])
    async def sync_server(server_id: int):
        return _gone_3xui_json()

    @admin_bp_instance.route('/api/servers/sync-status/<int:server_id>', methods=['GET'])
    async def api_sync_status(server_id: int):
        return _gone_3xui_json()

    @admin_bp_instance.route('/settings/servers/delete/<int:server_id>', methods=['POST'])
    async def delete_server(server_id):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/move_up/<int:server_id>', methods=['POST'])
    async def move_server_up(server_id):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/settings/servers/move_down/<int:server_id>', methods=['POST'])
    async def move_server_down(server_id):
        return redirect(url_for('admin.remnawave_dashboard'))

    @admin_bp_instance.route('/api/servers/reorder', methods=['POST'])
    async def api_servers_reorder():
        return _gone_3xui_json()

    @admin_bp_instance.route('/api/servers/<int:server_id>/key_template', methods=['POST'])
    async def api_server_key_template_update(server_id: int):
        return _gone_3xui_json()

    # ── Бэкап БД ─────────────────────────────────────────────────────────────

    def _backup_env_path(db_path: str) -> str | None:
        db_dir = os.path.dirname(os.path.abspath(db_path))
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        for candidate in (os.path.join(db_dir, '.env'), os.path.join(project_root, '.env')):
            if os.path.isfile(candidate):
                return candidate
        return None

    def _file_size(path: str | None) -> int | None:
        if not path or not os.path.isfile(path):
            return None
        try:
            return os.path.getsize(path)
        except OSError:
            return None

    @admin_bp_instance.route('/settings/backup', methods=['GET', 'POST'])
    async def settings_backup():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.async_db import async_query_db, async_execute_db, ensure_backup_settings_schema

        await ensure_backup_settings_schema()

        row = await async_query_db("SELECT * FROM backup_settings LIMIT 1", (), one=True)
        if not row:
            await async_execute_db(
                "INSERT INTO backup_settings (admin_telegram_id, interval_hours, enabled) VALUES (?, ?, ?)",
                ('', 3, 0),
            )
            row = await async_query_db("SELECT * FROM backup_settings LIMIT 1", (), one=True)

        if request.method == 'POST':
            form = await request.form
            enabled = 1 if form.get('enabled') else 0
            s3_enabled = 1 if form.get('s3_enabled') else 0
            remnawave_panel_enabled = 1 if form.get('remnawave_panel_enabled') else 0
            try:
                interval_hours = max(1, min(168, int(form.get('interval_hours') or 3)))
            except (TypeError, ValueError):
                interval_hours = 3
            admin_telegram_id = (form.get('admin_telegram_id') or '').strip()
            s3_endpoint = (form.get('s3_endpoint') or '').strip()
            s3_region = (form.get('s3_region') or '').strip()
            s3_bucket = (form.get('s3_bucket') or '').strip()
            s3_access_key = (form.get('s3_access_key') or '').strip()
            s3_prefix = (form.get('s3_prefix') or '').strip()
            s3_secret_key = (form.get('s3_secret_key') or '').strip()

            if s3_secret_key:
                await async_execute_db(
                    "UPDATE backup_settings SET admin_telegram_id=?, interval_hours=?, enabled=?, "
                    "s3_enabled=?, s3_endpoint=?, s3_region=?, s3_bucket=?, s3_access_key=?, "
                    "s3_secret_key=?, s3_prefix=?, remnawave_panel_enabled=? WHERE id=?",
                    (
                        admin_telegram_id, interval_hours, enabled,
                        s3_enabled, s3_endpoint, s3_region, s3_bucket,
                        s3_access_key, s3_secret_key, s3_prefix,
                        remnawave_panel_enabled, row['id'],
                    ),
                )
            else:
                await async_execute_db(
                    "UPDATE backup_settings SET admin_telegram_id=?, interval_hours=?, enabled=?, "
                    "s3_enabled=?, s3_endpoint=?, s3_region=?, s3_bucket=?, s3_access_key=?, "
                    "s3_prefix=?, remnawave_panel_enabled=? WHERE id=?",
                    (
                        admin_telegram_id, interval_hours, enabled,
                        s3_enabled, s3_endpoint, s3_region, s3_bucket,
                        s3_access_key, s3_prefix, remnawave_panel_enabled, row['id'],
                    ),
                )
            await flash('Настройки бэкапа сохранены.', 'success')
            return redirect(url_for('admin.settings_backup'))

        db_path = current_app.config.get('DATABASE_PATH', '')
        env_path = _backup_env_path(db_path) if db_path else None
        dev_db = _devices_db_path()
        devices_db_present = bool(dev_db and os.path.isfile(dev_db))
        notify_backup_ready = False
        try:
            from web_admin.core.notify_bot import has_recipients
            notify_backup_ready = await has_recipients('backup')
        except Exception:
            pass
        remnawave_panel = await asyncio.get_running_loop().run_in_executor(
            None, inspect_local_panel,
        )
        return await render_template(
            'settings_backup.html',
            backup=row,
            notify_backup_ready=notify_backup_ready,
            db_path=db_path,
            db_size=_file_size(db_path),
            env_present=bool(env_path),
            env_path=env_path,
            env_size=_file_size(env_path),
            devices_db_present=devices_db_present,
            devices_db_size=_file_size(dev_db) if devices_db_present else None,
            remnawave_panel=remnawave_panel,
            backup_running=is_manual_backup_running(),
        )

    @admin_bp_instance.route('/manual_backup', methods=['POST'])
    async def manual_backup():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.async_db import async_query_db, ensure_backup_settings_schema

        await ensure_backup_settings_schema()

        row = await async_query_db("SELECT * FROM backup_settings LIMIT 1", (), one=True)
        if not row:
            await flash('Настройки бэкапа не найдены.', 'danger')
            return redirect(url_for('admin.settings_backup'))

        s3_enabled = int(row.get('s3_enabled') or 0)
        from web_admin.core.notify_bot import has_recipients
        telegram_ready = (not s3_enabled) and await has_recipients('backup')
        if not telegram_ready and not s3_enabled:
            await flash(
                'Включите бот уведомлений (токен + /start от admin_ids) или S3.',
                'warning',
            )
            return redirect(url_for('admin.settings_backup'))

        db_path = current_app.config.get('DATABASE_PATH', '')
        if not db_path or not os.path.isfile(db_path):
            await flash('Файл БД не найден.', 'danger')
            return redirect(url_for('admin.settings_backup'))

        env_path = _backup_env_path(db_path)
        extra_dbs: list[str] = []
        dev_db = _devices_db_path()
        if dev_db and os.path.isfile(dev_db):
            extra_dbs.append(dev_db)

        if is_manual_backup_running():
            await flash('Бэкап уже идёт в фоне. Дождитесь файлов в Telegram или S3.', 'warning')
            return redirect(url_for('admin.settings_backup'))

        moscow_tz = pytz.timezone('Europe/Moscow')
        now = datetime.now(moscow_tz)
        timestamp = now.strftime('%Y-%m-%d_%H-%M-%S')
        zip_filename = f'backup_{timestamp}.zip'
        included = ['БД']
        if extra_dbs:
            included.append('devices/devices.db')
        if env_path:
            included.append('.env')

        started = start_manual_backup_background(
            db_path=db_path,
            env_path=env_path,
            extra_dbs=extra_dbs,
            row=dict(row),
            telegram_ready=telegram_ready,
            s3_enabled=s3_enabled,
            now=now,
            zip_filename=zip_filename,
            caption_bot=(
                f'Ручной бэкап ({", ".join(included)})\n'
                f'Дата: {now.strftime("%Y-%m-%d %H:%M:%S")} МСК'
            ),
            caption_panel=(
                f'Бекап панели Remnawave (backup-restore.sh)\n'
                f'Дата: {now.strftime("%Y-%m-%d %H:%M:%S")} МСК'
            ),
            panel_enabled=bool(int(row.get('remnawave_panel_enabled') or 0)),
        )
        if started:
            await flash(
                'Бэкап запущен в фоне. Страницу можно закрыть — файлы придут в Telegram или S3.',
                'success',
            )
        else:
            await flash('Бэкап уже идёт в фоне. Дождитесь файлов в Telegram или S3.', 'warning')
        return redirect(url_for('admin.settings_backup'))

    # ── Доп возможности (доп. ссылки в подписке; «Помощь клиенту» — в Задачах) ──

    _SUBSCRIPTION_EXTRA_KEYS = ('sub_extra_links_active',)

    @admin_bp_instance.route('/settings/REDACTED_CONFIG_VALUE', methods=['GET', 'POST'])
    async def settings_subscription():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.async_db import async_query_db, async_execute_db

        all_keys = _SUBSCRIPTION_EXTRA_KEYS + ('sub_extra_links_position',)
        placeholders = ','.join('?' for _ in all_keys)
        rows = await async_query_db(
            f"SELECT key, value, description FROM settings WHERE key IN ({placeholders})",
            all_keys,
        )
        by_key = {r['key']: r for r in (rows or [])}

        if request.method == 'POST':
            form = await request.form

            extra_links = [
                (link or '').strip()
                for link in form.getlist('sub_extra_links_active[]')
                if (link or '').strip()
            ]
            extra_json = json.dumps(extra_links, ensure_ascii=False)
            if 'sub_extra_links_active' in by_key:
                await async_execute_db(
                    "UPDATE settings SET value = ? WHERE key = ?", (extra_json, 'sub_extra_links_active')
                )
            else:
                await async_execute_db(
                    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                    ('sub_extra_links_active', extra_json, 'Доп. ссылки в подписке (JSON)'),
                )

            extra_position = (form.get('sub_extra_links_position') or 'bottom').strip().lower()
            if extra_position != 'top':
                extra_position = 'bottom'
            await async_execute_db(
                "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (
                    'sub_extra_links_position',
                    extra_position,
                    'Позиция доп. ссылок в подписке: top или bottom',
                ),
            )

            await app_conf.load_settings()
            await reload_bot_settings()
            await flash('Настройки сохранены.', 'success')
            return redirect(url_for('admin.settings_REDACTED_CONFIG_VALUE'))

        def _setting_dict(key: str) -> dict:
            row = by_key.get(key)
            return {
                'key': key,
                'value': (row['value'] if row else '') or '',
                'description': (row['description'] if row else key) or key,
            }

        grouped_settings = {
            'Доп возможности': [_setting_dict(k) for k in _SUBSCRIPTION_EXTRA_KEYS],
        }

        raw_extra = by_key.get('sub_extra_links_active', {}).get('value') or ''
        extra_links_list: list[str] = []
        if raw_extra:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, list):
                    extra_links_list = [str(x) for x in parsed if x]
            except (ValueError, TypeError):
                pass

        return await render_template(
            'settings_REDACTED_CONFIG_VALUE.html',
            grouped_settings=grouped_settings,
            extra_links_list=extra_links_list,
            extra_links_position=(by_key.get('sub_extra_links_position', {}).get('value') or 'bottom'),
        )

