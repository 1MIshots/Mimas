"""Справочник переменных для настраиваемых текстов бота (settings text_*).

Используется в веб-админке при редактировании текстов.
"""
from __future__ import annotations

from typing import Any

# Дефолт текста при первой выдаче триала (вместо text_welcome_message).
DEFAULT_TEXT_TRIAL_SUBSCRIPTION = (
    "<blockquote>📍 <i>Пробный доступ активирован на</i> <b>{days} день.</b>\n"
    "<i>Спасибо, что выбрали нас❤️!</i>\n"
    "\n"
    "<b>🗓️ Действует до:</b> {expiry_date}\n"
    "\n"
    "<b>📱 Устройства:</b> {devices_used} из {limit_ip}</blockquote>"
)

DEFAULT_TEXT_PROMO_CODE_SUCCESS_GB = (
    "✅ Промокод <b>{code}</b> успешно активирован!\n\n"
    "Ваша подписка продлена на {days} дней.\n"
    "Так же добавлен трафик <b>{gb} GB</b>\n"
    "Новая дата окончания: {expiry_date}"
)

# name — имя в шаблоне {name} или {name:.2f}; label — подпись в UI
TEXT_SETTING_VARIABLES: dict[str, list[dict[str, str]]] = {
    # 👋 Приветствие и подписка
    "text_welcome_message": [
        {"name": "user_name", "label": "Имя пользователя"},
        {"name": "project_name", "label": "Название проекта"},
    ],
    "text_REDACTED_CONFIG_VALUE_info": [
        {"name": "status", "label": "Статус подписки (например «Активна ✅»)"},
        {"name": "expiry_date", "label": "Дата окончания подписки"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "devices_used", "label": "Сколько устройств занято (HWID)"},
        {"name": "traffic", "label": "Строка трафика Remnawave или «—»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
    ],
    "text_REDACTED_CONFIG_VALUE_expired_main": [],
    "text_trial_REDACTED_CONFIG_VALUE": [
        {"name": "days", "label": "Длительность пробного периода (дней)"},
        {"name": "expiry_date", "label": "Дата окончания пробного периода"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "devices_used", "label": "Сколько устройств занято (HWID)"},
        {"name": "traffic", "label": "Строка трафика Remnawave или «—»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
    ],
    # 💳 Оплата
    "text_payment_success": [
        {"name": "days", "label": "Оплаченный срок (дней)"},
        {"name": "expiry_date", "label": "Новая дата окончания подписки"},
    ],
    "text_payment_grant_failed": [],
    "text_payment_traffic_grant_failed": [],
    "text_payment_checking": [],
    "text_payment_not_found": [],
    "text_payment_pending": [],
    "text_payment_canceled_or_failed": [],
    # 🎟️ Промокоды
    "text_promo_code_prompt": [],
    "text_promo_code_invalid": [],
    "text_promo_code_already_used": [],
    "text_promo_code_success": [
        {"name": "code", "label": "Код промокода"},
        {"name": "days", "label": "Добавлено дней"},
        {"name": "expiry_date", "label": "Новая дата окончания"},
    ],
    "text_promo_code_successgb": [
        {"name": "code", "label": "Код промокода"},
        {"name": "days", "label": "Добавлено дней"},
        {"name": "gb", "label": "Добавлено гигабайт"},
        {"name": "expiry_date", "label": "Новая дата окончания"},
    ],
    # 👥 Реферальная программа
    "text_referral_program": [
        {"name": "ref_link", "label": "Реферальная ссылка Telegram"},
        {"name": "ref_link_url", "label": "Реферальная ссылка сайта (если настроен website_url)"},
        {"name": "used_invites", "label": "Приглашений сегодня"},
        {"name": "remaining_invites", "label": "Осталось приглашений (всегда «бесконечно»)"},
        {"name": "max_per_day", "label": "Лимит в день (всегда «бесконечно»)"},
        {"name": "join_days", "label": "Бонус за первое подключение (дней)"},
        {"name": "payment_days", "label": "Бонус за первый платёж (дней)"},
    ],
    "text_ref_bonus_on_join": [
        {"name": "days", "label": "Начислено дней бонуса"},
    ],
    "text_ref_bonus_on_payment": [
        {"name": "days", "label": "Начислено дней бонуса"},
    ],
    "text_referral_share": [
        {"name": "ref_link", "label": "Реферальная ссылка Telegram — подставляется в текст «Поделиться» как есть"},
        {"name": "ref_link_url", "label": "Реферальная ссылка сайта (SITE_URL/?ref=id) — подставляется в текст как есть"},
    ],
    # 💠 Партнёрская программа
    "text_partner_program": [
        {"name": "balance_str", "label": "Баланс партнёра (₽)"},
        {"name": "percent", "label": "Процент отчислений"},
        {"name": "ref_count", "label": "Число приглашённых"},
        {"name": "pay_count", "label": "Число оплат приглашённых"},
        {"name": "link_line", "label": "Блок со ссылками (Telegram / сайт), формируется ботом"},
        {"name": "min_withdraw", "label": "Минимальная сумма вывода (₽)"},
    ],
    "text_partner_withdraw": [
        {"name": "balance_str", "label": "Текущий баланс (₽)"},
        {"name": "user_id", "label": "Telegram ID пользователя"},
    ],
    # 📘 О сервисе
    "text_about_service": [
        {"name": "project_name", "label": "Название проекта"},
    ],
    # 💬 Поддержка
    "text_support": [
        {"name": "user_id", "label": "Telegram ID пользователя"},
    ],
    # 🔔 Уведомления
    "text_REDACTED_CONFIG_VALUE_expiring": [],
    "text_REDACTED_CONFIG_VALUE_expired": [],
    "text_remnawave_traffic_exhausted": [
        {"name": "used_gb", "label": "Использовано GB (можно {used_gb:.2f})"},
        {"name": "limit_gb", "label": "Лимит GB (можно {limit_gb:.2f})"},
    ],
    "text_remnawave_traffic_trial": [
        {"name": "used_gb", "label": "Использовано GB (можно {used_gb:.2f})"},
        {"name": "limit_gb", "label": "Лимит GB (можно {limit_gb:.2f})"},
    ],
    "text_REDACTED_CONFIG_VALUE_revoke": [],
    "text_return_discount": [
        {"name": "percent", "label": "Процент скидки возвращения"},
    ],
    # 🌐 Личный кабинет
    "text_website_cabinet_no_email": [],
    "text_website_cabinet_active": [],
    "text_website_cabinet_expired": [],
    # 📱 Мои устройства
    "text_add_device": [
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "devices_used", "label": "Сколько устройств занято (HWID)"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
    ],
    "text_my_devices": [
        {"name": "devices_used", "label": "Сколько устройств в списке"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
        {"name": "page", "label": "Текущая страница списка"},
        {"name": "pages", "label": "Всего страниц"},
        {"name": "page_info", "label": "« · стр. 1/2» или пусто, если страница одна"},
    ],
    "text_my_devices_locked": [
        {"name": "devices_used", "label": "Сколько устройств в списке"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
        {"name": "page", "label": "Текущая страница списка"},
        {"name": "pages", "label": "Всего страниц"},
        {"name": "page_info", "label": "« · стр. 1/2» или пусто, если страница одна"},
    ],
    "text_my_devices_empty": [
        {"name": "devices_used", "label": "Сколько устройств занято (обычно 0)"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
    ],
    "text_my_device_manage": [
        {"name": "app", "label": "Приложение (Happ, v2rayN, Другие…)"},
        {"name": "model", "label": "Модель устройства"},
        {"name": "hwid", "label": "HWID целиком"},
        {"name": "name", "label": "Пользовательское имя или пусто"},
        {"name": "name_line", "label": "Строка «Имя устройства: …» с переносом, если имя задано"},
        {"name": "max_len", "label": "Максимум символов в имени"},
        {"name": "devices_used", "label": "Сколько устройств занято (HWID)"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
        {"name": "added_at", "label": "Первое добавление — дата (МСК)"},
        {"name": "added_ago", "label": "Первое добавление — сколько назад (дн. ч. мин.)"},
        {"name": "updated_at", "label": "Последнее обновление подписки — дата (МСК)"},
        {"name": "updated_ago", "label": "Последнее обновление подписки — сколько назад (дн. ч. мин.)"},
    ],
    "text_my_device_manage_locked": [
        {"name": "app", "label": "Приложение (Happ, v2rayN, Другие…)"},
        {"name": "model", "label": "Модель устройства"},
        {"name": "hwid", "label": "HWID целиком"},
        {"name": "name", "label": "Пользовательское имя или пусто"},
        {"name": "name_line", "label": "Строка «Имя устройства: …» с переносом, если имя задано"},
        {"name": "max_len", "label": "Максимум символов в имени"},
        {"name": "devices_used", "label": "Сколько устройств занято (HWID)"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
        {"name": "added_at", "label": "Первое добавление — дата (МСК)"},
        {"name": "added_ago", "label": "Первое добавление — сколько назад (дн. ч. мин.)"},
        {"name": "updated_at", "label": "Последнее обновление подписки — дата (МСК)"},
        {"name": "updated_ago", "label": "Последнее обновление подписки — сколько назад (дн. ч. мин.)"},
    ],
    "text_my_device_rename": [
        {"name": "max_len", "label": "Максимум символов в имени"},
        {"name": "app", "label": "Приложение текущего устройства"},
        {"name": "model", "label": "Модель устройства"},
        {"name": "name", "label": "Текущее пользовательское имя или пусто"},
        {"name": "devices_used", "label": "Сколько устройств занято (HWID)"},
        {"name": "limit_ip", "label": "Лимит устройств или «Без лимита»"},
        {"name": "sub_link", "label": "Ссылка на страницу подписки"},
        {"name": "added_at", "label": "Первое добавление — дата (МСК)"},
        {"name": "added_ago", "label": "Первое добавление — сколько назад (дн. ч. мин.)"},
        {"name": "updated_at", "label": "Последнее обновление подписки — дата (МСК)"},
        {"name": "updated_ago", "label": "Последнее обновление подписки — сколько назад (дн. ч. мин.)"},
    ],
    "text_my_trash_moved": [],
    "text_my_trash_empty": [],
    "text_my_trash_list": [
        {"name": "count", "label": "Сколько устройств в корзине"},
    ],
    "text_my_trash_device": [
        {"name": "model", "label": "Имя или модель"},
        {"name": "os", "label": "ОС и версия"},
        {"name": "app", "label": "Приложение"},
        {"name": "hwid", "label": "HWID целиком"},
        {"name": "deleted", "label": "Когда удалено (МСК)"},
    ],
    "text_my_trash_clear_ask": [],
    "text_my_trash_restored": [],
    "text_my_trash_cleared": [],
    # 📱 Расширение лимита устройств
    "text_device_upgrade_select": [
        {"name": "current_limit", "label": "Текущий лимит устройств"},
        {"name": "REDACTED_CONFIG_VALUE_end_date", "label": "Дата окончания подписки"},
        {"name": "days_left", "label": "Дней до конца подписки"},
        {"name": "days_left_word", "label": "Слово «день/дня/дней»"},
    ],
    "text_device_upgrade_confirm": [
        {"name": "old_limit", "label": "Старый лимит"},
        {"name": "new_limit", "label": "Новый лимит"},
        {"name": "new_limit_word", "label": "Слово «устройство/устройства/устройств»"},
        {"name": "REDACTED_CONFIG_VALUE_end_date", "label": "Дата окончания подписки"},
        {"name": "price", "label": "Сумма к оплате"},
        {"name": "days_left", "label": "Дней до конца подписки"},
        {"name": "days_left_word", "label": "Слово «день/дня/дней»"},
        {"name": "monthly_line", "label": "Строка «≈ N ₽/мес» (может быть пустой)"},
    ],
    "text_device_upgrade_payment": [
        {"name": "old_limit", "label": "Старый лимит"},
        {"name": "new_limit", "label": "Новый лимит"},
        {"name": "new_limit_word", "label": "Слово «устройство/устройства/устройств»"},
        {"name": "price", "label": "Сумма к оплате"},
    ],
    "text_device_downgrade_confirm": [
        {"name": "old_limit", "label": "Старый лимит"},
        {"name": "new_limit", "label": "Новый лимит"},
        {"name": "new_limit_word", "label": "Слово «устройство/устройства/устройств»"},
        {"name": "monthly_line", "label": "Блок «Подписка далее» (может быть пустым)"},
    ],
    # 📈 Докупка трафика
    "text_traffic_renewal_select": [
        {"name": "traffic_info", "label": "Блок текущего трафика (может быть пустым)"},
    ],
    "text_traffic_renewal_confirm": [
        {"name": "tariff_name", "label": "Название тарифа"},
        {"name": "tariff_gb", "label": "GB к добавлению"},
        {"name": "new_traffic_limit_gb", "label": "Новый лимит GB"},
        {"name": "price", "label": "Стоимость (₽)"},
        {"name": "description", "label": "Описание тарифа докупки"},
    ],
    "text_traffic_renewal_payment": [
        {"name": "traffic_gb", "label": "GB к добавлению"},
        {"name": "price", "label": "Стоимость"},
        {"name": "currency", "label": "Валюта (₽, XTR, …)"},
        {"name": "description", "label": "Описание тарифа докупки"},
    ],
    # 🤖 Защита от ботов
    "bot_protection_text": [
        {"name": "question", "label": "Текст задачи капчи"},
    ],
    "bot_protection_wrong_text": [
        {"name": "question", "label": "Текст новой задачи капчи"},
    ],
    "bot_protection_success_text": [],
    # Прочие частые ключи
    "text_error_general": [],
    "text_error_creating_user": [],
}


def get_text_setting_variables(key: str) -> list[dict[str, str]] | None:
    """Возвращает список переменных для ключа или None, если ключ не описан."""
    if key in TEXT_SETTING_VARIABLES:
        return TEXT_SETTING_VARIABLES[key]
    if key.startswith("text_device_upgrade_reason_"):
        return []
    return None


def variables_hint_for_description(key: str) -> str | None:
    """Краткая строка для поля description в БД (не перезаписывает существующие)."""
    vars_ = get_text_setting_variables(key)
    if vars_ is None:
        return None
    if not vars_:
        return "Статичный текст — переменные не используются."
    names = ", ".join(f"{{{v['name']}}}" for v in vars_)
    return f"Переменные: {names}"


def all_text_setting_variables_for_admin() -> dict[str, Any]:
    """Словарь для шаблона админки: key → [{name, label}, …] или []."""
    from src.texts import DEVICE_UPGRADE_REASON_ORDER, device_upgrade_reason_setting_key

    out: dict[str, Any] = dict(TEXT_SETTING_VARIABLES)
    for reason_id in DEVICE_UPGRADE_REASON_ORDER:
        out[device_upgrade_reason_setting_key(reason_id)] = []
    return out
