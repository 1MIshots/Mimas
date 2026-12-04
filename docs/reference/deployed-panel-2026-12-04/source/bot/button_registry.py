"""Реестр стилизуемых inline-кнопок бота.

Каждая запись описывает одну логическую кнопку: ключ настройки (используется
как `app_conf.get(key, ...)` для текста), группу, читаемый ярлык, и дефолтные
text/style/icon, которые применяются если в БД для соответствующего ключа
ещё ничего не сохранено.

Хранение в БД (таблица `settings`):
- `<key>`            — текст кнопки (ровно как было раньше)
- `<key>__style`     — стиль: '' | 'primary' | 'success' | 'danger'
- `<key>__icon`      — `icon_custom_emoji_id` (Telegram Premium custom emoji)

Сборка кнопки происходит через `button_helpers.btn(key, ...)`.
"""

from typing import Any

# Допустимые значения стилей. Пустая строка = «без стиля» (обычная серая кнопка).
ALLOWED_STYLES = ('', 'primary', 'success', 'danger')

# Допустимые значения «kind» — режим открытия для кнопок группы «Подключение».
# 'url'    — открыть ссылку в браузере;
# 'webapp' — открыть Telegram WebApp поверх чата.
ALLOWED_KINDS = ('url', 'webapp')

# Кнопки, у которых поддерживается переключение url/webapp.
KIND_AWARE_KEYS: tuple[str, ...] = ('btn_iphone', 'btn_android', 'btn_router', 'btn_connect', 'btn_connect2')

# Кнопки, у которых поддерживается отдельный тумблер видимости
# (помимо тумблера всей группы). Хранится в settings под ключом `<key>__enabled`.
# Значение '0' = скрыто; '1' (или нет ключа) = показывается.
PER_BUTTON_TOGGLE_KEYS: tuple[str, ...] = ('btn_iphone', 'btn_android', 'btn_connect', 'btn_connect2')

# Группа «Подключение» имеет один общий тумблер «включена / выключена»,
# который скрывает весь ряд iPhone/Android/Connect.
GROUP_TOGGLE_KEYS: dict[str, str] = {
    # group_id -> settings key (значение '0' = группа отключена; '1' (или нет ключа) = включена)
    'connect': 'group_connect_enabled',
}

# Описание групп для UI админки.
BUTTON_GROUPS = [
    ('connect',   '📲 Подключение'),
    ('main_menu', '🏠 Главное меню'),
    ('payment',   '💳 Оплата'),
    ('service',   'ℹ️ Сервис и навигация'),
    ('referral',  '🎁 Рефералы и партнёры'),
    ('renew',     '🔄 Продление (CloudTips)'),
]


def _b(key: str, group: str, label: str, default_text: str,
       default_style: str = '', default_icon: str = '',
       default_kind: str = '',
       template_vars: list | None = None,
       preview_sample: dict | None = None) -> dict:
    item = {
        'key': key,
        'group': group,
        'label': label,
        'default_text': default_text,
        'default_style': default_style,
        'default_icon': default_icon,
        'default_kind': default_kind,
    }
    if template_vars:
        item['template_vars'] = template_vars
    if preview_sample:
        item['preview_sample'] = preview_sample
    return item


# --- Реестр кнопок -----------------------------------------------------------
BUTTON_REGISTRY: list[dict[str, Any]] = [
    # 📲 Подключение (ряд под главным меню)
    _b('btn_iphone',  'connect', 'iPhone',                 'iPhone',                                 default_kind='url'),
    _b('btn_android', 'connect', 'Android',                'Android',                                default_kind='url'),
    _b('btn_connect', 'connect', 'Подключиться (WebApp)',  'Подключиться',                           default_kind='webapp'),
    # Показывается только при заполненном sub_page_url2.
    _b('btn_connect2', 'connect', 'Подключиться 2 (sub_page_url2)', '🔁 Альтернативное подключение', default_kind='webapp'),

    # 🏠 Главное меню
    _b('btn_renew_sub',       'main_menu', 'Продлить подписку',         '🔄 Продлить',                ''),
    _b('btn_free_renew',      'main_menu', 'Продлить бесплатно (newsletter)', '🆓 Продлить подписку бесплатно', ''),
    _b('btn_traffic_renewal', 'main_menu', 'Докупить гигабайты',        '📈 Докупить гигабайты',      ''),
    _b('btn_device_upgrade',  'main_menu', 'Расширить лимит устройств', '📱 Расширить лимит устройств', ''),
    _b('btn_device_downgrade', 'service', 'Уменьшить лимит устройств', '⬇️ Уменьшить лимит устройств', ''),
    _b('btn_device_downgrade_apply', 'service', 'Применить понижение лимита', '✅ Применить понижение', ''),
    _b('btn_website_access',     'main_menu', 'Личный кабинет (главное меню)', '🌐 Личный кабинет',         ''),
    _b('btn_website_open',       'main_menu', 'Открыть личный кабинет (magic link)', '🌐 Открыть личный кабинет', ''),
    _b('btn_website_link_email', 'main_menu', 'Привязать email (в кабинете)',  '📧 Привязать email',        ''),
    _b('btn_my_devices',         'main_menu', 'Мои устройства',                '📱 Мои устройства',         ''),
    _b('btn_add_device',         'main_menu', 'Добавить устройство',           '➕ Добавить устройство',    ''),
    _b('btn_my_device_rename',   'main_menu', 'Назначить имя устройства',      '✏️ Назначить имя',          'primary'),
    _b('btn_my_device_delete',   'main_menu', 'Удалить устройство',            '🗑 Удалить',                 'danger'),
    _b('btn_my_trash',           'main_menu', 'Корзина устройств ({count})',   '🗑 Корзина ({count})',        ''),
    _b('btn_my_trash_restore',   'main_menu', 'Восстановить устройство из корзины', '♻️ Восстановить',       'success'),
    _b('btn_my_trash_clear',     'main_menu', 'Очистить корзину устройств',    '🧹 Очистить корзину',        'danger'),
    _b('btn_my_trash_clear_confirm', 'main_menu', 'Подтвердить очистку корзины', '✅ Да, очистить',          'danger'),
    _b('btn_my_trash_clear_cancel',  'main_menu', 'Отмена очистки корзины',    '❌ Отмена',                  ''),
    _b('btn_support',         'main_menu', 'Поддержка',                 '💬 Поддержка',               ''),
    _b('btn_about_service',   'main_menu', 'О сервисе',                 'ℹ️ О сервисе',               ''),
    _b('btn_bot_custom_url',  'main_menu', 'КастомURL',                 '🔗 КастомURL',               ''),
    _b('btn_bot_channel',     'main_menu', 'Наш канал',                 '📣 Наш канал',               ''),
    _b('btn_channel_subscribe', 'main_menu', 'Подписаться на канал (обязательная подписка)', '📢 Подписаться на канал', ''),
    _b('btn_check_REDACTED_CONFIG_VALUE', 'main_menu', 'Проверить подписку',      '✅ Проверить подписку',       'success'),

    # 💳 Оплата
    _b('btn_payment_yookassa',  'payment', 'YooKassa',          '💳 YooKassa',              ''),
    _b('btn_payment_yoomoney',  'payment', 'YooMoney',          '💰 YooMoney',              ''),
    _b('btn_payment_cryptobot', 'payment', 'CryptoBot',         '💎 CryptoBot',             ''),
    _b('btn_payment_tgstar',    'payment', 'Telegram Stars',    '⭐️ TG Star',               ''),
    _b('btn_payment_platega',   'payment', 'Platega (СБП)',     '🏦 Platega (СБП)',         ''),
    _b('btn_payment_paydex',    'payment', 'Paydex',            '💳 Paydex',                ''),
    _b('btn_payment_wata',      'payment', 'Wata',              '💳 Wata',                  ''),
    _b('btn_payment_wata2',     'payment', 'Wata 2',            '💳 Wata 2',                ''),
    _b('btn_payment_manual',    'payment', 'CloudTips (СБП)',   '💸 CloudTips(СБП-Картой)', ''),
    # Список тарифов при продлении: текст собирается из шаблона с переменными
    _b(
        'btn_renew_tariff', 'payment',
        'Тариф в списке продления',
        '{name} • {price} {currency} ({limit})',
        template_vars=[
            {'name': 'name', 'label': 'Название тарифа', 'short': 'название'},
            {'name': 'price', 'label': 'Цена (уже со скидкой, если есть)', 'short': 'цена'},
            {'name': 'currency', 'label': 'Валюта', 'short': 'валюта'},
            {'name': 'limit', 'label': '«3 устр.» или «без лимита»', 'short': 'лимит'},
            {'name': 'limit_ip', 'label': 'Число устройств (0 = безлимит)', 'short': 'число'},
            {'name': 'days', 'label': 'Срок тарифа в днях', 'short': 'дни'},
        ],
        preview_sample={
            'name': '30 дней',
            'price': '299',
            'currency': 'RUB',
            'limit': '3 устр.',
            'limit_ip': '3',
            'days': '30',
        },
    ),
    _b(
        'btn_device_upgrade_option', 'payment',
        'Вариант лимита (расширение устройств)',
        '📱 Лимит устройств {new_limit} • {price}',
        template_vars=[
            {'name': 'new_limit', 'label': 'Новый лимит (число)', 'short': 'новый'},
            {'name': 'new_limit_word', 'label': '«устройство / устройства / устройств»', 'short': 'слово'},
            {'name': 'old_limit', 'label': 'Текущий лимит', 'short': 'текущий'},
            {'name': 'added', 'label': 'Сколько слотов добавляется', 'short': 'плюс'},
            {'name': 'price', 'label': 'Цена пересчёта (уже с ₽)', 'short': 'цена'},
            {'name': 'days_left', 'label': 'Осталось дней подписки', 'short': 'дней'},
        ],
        preview_sample={
            'new_limit': '5',
            'new_limit_word': 'устройств',
            'old_limit': '3',
            'added': '2',
            'price': '150 ₽',
            'days_left': '15',
        },
    ),
    _b(
        'btn_device_downgrade_option', 'payment',
        'Вариант лимита (уменьшение устройств)',
        '📱 Лимит {new_limit}',
        template_vars=[
            {'name': 'new_limit', 'label': 'Новый (пониженный) лимит', 'short': 'новый'},
            {'name': 'new_limit_word', 'label': '«устройство / устройства / устройств»', 'short': 'слово'},
            {'name': 'old_limit', 'label': 'Текущий лимит', 'short': 'текущий'},
            {'name': 'old_limit_word', 'label': 'Слово для текущего лимита', 'short': 'слово тек.'},
            {'name': 'removed', 'label': 'Сколько слотов снимается', 'short': 'минус'},
        ],
        preview_sample={
            'new_limit': '3',
            'new_limit_word': 'устройства',
            'old_limit': '5',
            'old_limit_word': 'устройств',
            'removed': '2',
        },
    ),
    _b(
        'btn_traffic_tariff', 'payment',
        'Тариф докупки трафика',
        '{name} - {price} {currency}',
        template_vars=[
            {'name': 'name', 'label': 'Название тарифа', 'short': 'название'},
            {'name': 'price', 'label': 'Цена', 'short': 'цена'},
            {'name': 'gb', 'label': 'Гигабайты', 'short': 'GB'},
            {'name': 'currency', 'label': 'Валюта (₽)', 'short': 'валюта'},
        ],
        preview_sample={
            'name': '50 GB',
            'price': '100',
            'gb': '50',
            'currency': '₽',
        },
    ),
    _b('btn_activate_code',     'payment', 'Оплатить кодом',    '🎟️ Оплатить кодом',        ''),
    # Единая кнопка перехода по ссылке на оплату (YooKassa, Platega, Wata, CryptoBot, YooMoney, расширение лимита)
    _b('btn_payment_pay_link',  'payment', 'Перейти к оплате (ссылка)', '💳 Оплатить',              ''),
    # История платежей пользователя — открывает список последних транзакций
    _b('btn_payment_history',   'payment', 'История платежей',  '📖 История платежей',      ''),
    _b('btn_i_paid',            'payment', 'Я оплатил (CloudTips)', '✅ Я оплатил',          'success'),
    _b('btn_check_payment_status', 'payment', 'Проверить статус платежа', '🔍 Проверить статус', ''),

    # ℹ️ Сервис и навигация
    _b('btn_back_to_main',        'service', 'Назад в главное меню',          '⬅️ В главное меню',                       ''),
    _b('btn_back',                'service', 'Назад (внутри подменю)',        '⬅️ Назад',                       ''),
    _b('btn_restart',             'service', 'Старт (удалённый пользователь)', '🚀 Старт',                      'primary'),
    _b('btn_page_prev',           'service', 'Листание назад',                '◀️',                             ''),
    _b('btn_page_next',           'service', 'Листание вперёд',               '▶️',                             ''),
    _b('btn_renew_next_limit',    'service', 'Следующий лимит устройств (продление)', '➡️ след лимит устройств', ''),
    _b('btn_user_agreement',      'service', 'Пользовательское соглашение',   '📄 Пользовательское соглашение', ''),
    _b('btn_privacy_policy',      'service', 'Политика конфиденциальности',   '🔒 Политика конфиденциальности', ''),
    _b('btn_support_link',        'service', 'Перейти в поддержку (ссылка)',  '💬 Перейти в поддержку',         ''),
    _b('btn_support_custom_link', 'service', 'Кастомная ссылка поддержки',    '📞 Кастомная поддержка',         ''),

    # 🎁 Рефералы и партнёры
    _b('btn_referral',          'referral', 'Реферальная программа',          '🎁 Реферальная программа', ''),
    _b('btn_referral_share',    'referral', 'Поделиться (рефералы)',          '📤 Поделиться',            ''),
    _b('btn_referral_copy',     'referral', 'Скопировать (рефералы)',         '📋 Скопировать',           ''),
    _b('btn_referral_free_days','referral', 'Бесплатные дни (после оплаты)',  '🎁 Бесплатные дни',        ''),
    _b('btn_my_referrals',      'referral', 'Мои рефералы (список)',          '👥 Мои рефералы',          ''),
    _b('btn_partner_program',   'referral', 'Партнёрская программа',          '🤝 Партнёрская программа', ''),
    _b('btn_partner_accruals',  'referral', 'История начислений (партнёрка)', '📜 История начислений',    ''),
    _b('btn_partner_withdraw',  'referral', 'Запросить вывод (партнёрка)',    '💸 Запросить вывод',       ''),

    # 🔄 Продление (CloudTips quick links)
    _b('btn_renew_30', 'renew', 'Продлить на 30 дней (CloudTips)', 'Продлить на 30 дней', ''),
    _b('btn_renew_60', 'renew', 'Продлить на 60 дней (CloudTips)', 'Продлить на 60 дней', ''),
    _b('btn_renew_90', 'renew', 'Продлить на 90 дней (CloudTips)', 'Продлить на 90 дней', ''),
]

BUTTON_REGISTRY_MAP: dict[str, dict[str, Any]] = {b['key']: b for b in BUTTON_REGISTRY}


def style_meta_keys(key: str) -> tuple[str, str]:
    """Возвращает имена settings-ключей для style и icon данной кнопки."""
    return f"{key}__style", f"{key}__icon"


def kind_key(key: str) -> str:
    """settings-ключ режима открытия (url/webapp) для kind-aware кнопок."""
    return f"{key}__kind"


def is_kind_aware(key: str) -> bool:
    return key in KIND_AWARE_KEYS


def group_enabled_key(group_id: str) -> str | None:
    """settings-ключ тумблера «вся группа включена/выключена» либо None."""
    return GROUP_TOGGLE_KEYS.get(group_id)


def enabled_key(key: str) -> str:
    """settings-ключ персонального тумблера видимости кнопки."""
    return f"{key}__enabled"


def has_per_button_toggle(key: str) -> bool:
    return key in PER_BUTTON_TOGGLE_KEYS


def get_default(key: str) -> dict[str, str]:
    """Возвращает дефолтные text/style/icon/kind для кнопки из реестра.
    Если кнопки нет в реестре — возвращает пустые поля.
    """
    reg = BUTTON_REGISTRY_MAP.get(key) or {}
    return {
        'text':  reg.get('default_text', ''),
        'style': reg.get('default_style', ''),
        'icon':  reg.get('default_icon', ''),
        'kind':  reg.get('default_kind', ''),
    }


# --- Раскладка главного меню -------------------------------------------------

MAIN_MENU_LAYOUT_SETTING = 'main_menu_layout'

# Ключи, которые можно размещать в раскладке главного меню.
MAIN_MENU_LAYOUT_KEYS: frozenset[str] = frozenset({
    'btn_connect', 'btn_connect2', 'btn_iphone', 'btn_android',
    'btn_website_access', 'btn_my_devices',
    'btn_renew_sub', 'btn_traffic_renewal', 'btn_device_upgrade',
    'btn_referral', 'btn_partner_program', 'btn_support', 'btn_about_service',
    'btn_bot_custom_url', 'btn_bot_channel',
})

DEFAULT_MAIN_MENU_LAYOUT: list[list[str]] = [
    ['btn_connect'],
    ['btn_connect2'],
    ['btn_iphone', 'btn_android'],
    ['btn_website_access'],
    ['btn_my_devices'],
    ['btn_renew_sub'],
    ['btn_traffic_renewal'],
    ['btn_device_upgrade'],
    ['btn_referral', 'btn_support'],
    ['btn_partner_program'],
    ['btn_about_service'],
    ['btn_bot_custom_url'],
    ['btn_bot_channel'],
]


def parse_main_menu_layout(raw: str | list | None) -> list[list[str]]:
    """Разбирает JSON-раскладку; неизвестные ключи отбрасываются."""
    import json
    if not raw:
        return [list(row) for row in DEFAULT_MAIN_MENU_LAYOUT]
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, list):
            return [list(row) for row in DEFAULT_MAIN_MENU_LAYOUT]
    except (json.JSONDecodeError, TypeError):
        return [list(row) for row in DEFAULT_MAIN_MENU_LAYOUT]

    result: list[list[str]] = []
    seen: set[str] = set()
    for row in data:
        if isinstance(row, str):
            keys = [k.strip() for k in row.split(',') if k.strip()]
        elif isinstance(row, list):
            keys = [str(k).strip() for k in row if str(k).strip()]
        else:
            continue
        row_keys: list[str] = []
        for key in keys:
            if key not in MAIN_MENU_LAYOUT_KEYS or key in seen:
                continue
            row_keys.append(key)
            seen.add(key)
        if row_keys:
            result.append(row_keys)

    if not result:
        return [list(row) for row in DEFAULT_MAIN_MENU_LAYOUT]

    # Новые кнопки встают отдельной строкой после строки предыдущей по дефолту кнопки.
    prev_key = None
    for default_row in DEFAULT_MAIN_MENU_LAYOUT:
        for key in default_row:
            if key not in seen:
                pos = len(result)
                if prev_key is not None:
                    for i, row in enumerate(result):
                        if prev_key in row:
                            pos = i + 1
                            break
                result.insert(pos, [key])
                seen.add(key)
            prev_key = key
    return result
