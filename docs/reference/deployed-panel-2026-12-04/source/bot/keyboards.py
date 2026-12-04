from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder
from app_config import app_conf
from button_helpers import btn, connect_btn
from button_registry import MAIN_MENU_LAYOUT_SETTING, parse_main_menu_layout
from db_helpers import get_active_tariffs, get_user, user_can_topup_traffic


def _sub_url(base: str | None, sub_uuid: str | None) -> str:
    base = (base or '').strip().rstrip('/')
    if not base:
        return ''
    return f"{base}/sub/{sub_uuid}" if sub_uuid else f"{base}/sub/"


def _connect_urls(sub_uuid: str | None) -> tuple[str, str, str, str]:
    """(основная, apple, android, альтернативная из sub_page_url2 или '')."""
    connect_url = app_conf.get('sub_page_url', 'https://vpn.example.com') or ''
    full_url = f"{connect_url.rstrip('/')}/sub/{sub_uuid or ''}"
    return (
        full_url,
        f"{full_url.rstrip('/')}/apple",
        f"{full_url.rstrip('/')}/android",
        _sub_url(app_conf.get('sub_page_url2', ''), sub_uuid),
    )


async def _resolve_main_menu_button(key: str, *, user_id, has_active_sub, sub_uuid, connect_urls):
    """Возвращает InlineKeyboardButton или None, если кнопку показывать не нужно."""
    full_url, full_url_apple, full_url_android, full_url_alt = connect_urls

    if key == 'btn_connect':
        return connect_btn('btn_connect', target_url=full_url)
    if key == 'btn_connect2':
        if not full_url_alt:
            return None
        return connect_btn('btn_connect2', target_url=full_url_alt)
    if key == 'btn_iphone':
        return connect_btn('btn_iphone', target_url=full_url_apple)
    if key == 'btn_android':
        return connect_btn('btn_android', target_url=full_url_android)

    if key == 'btn_website_access':
        if str(app_conf.get('show_website_button', '0')) == '1':
            return btn('btn_website_access', callback_data='website_access')
        return None

    if key == 'btn_my_devices':
        if str(app_conf.get('hwid_limit_enabled', '0')) == '1' and sub_uuid:
            return btn('btn_my_devices', callback_data='my_devices')
        return None

    if key == 'btn_renew_sub':
        return btn('btn_renew_sub', callback_data='renew_choose_payment')

    if key == 'btn_traffic_renewal':
        traffic_renewal_enabled = str(app_conf.get('traffic_renewal_enabled', '0')) == '1'
        if not (traffic_renewal_enabled and has_active_sub and user_id):
            return None
        try:
            user_data = await get_user(user_id)
            if user_data:
                user_dict = dict(user_data)
                has_remnawave = bool(
                    user_dict.get('xui_client_uuid')
                    or user_dict.get('remnawave_short_uuid')
                    or user_dict.get('remnawave_username')
                )
                if has_remnawave:
                    if not await user_can_topup_traffic(user_id):
                        return None
                    return btn('btn_traffic_renewal', callback_data='traffic_renewal_choose_payment')
        except Exception:
            pass
        return None

    if key == 'btn_device_upgrade':
        # Не завязываем на активную подписку: уменьшение лимита нужно и после истечения
        # (перед более дешёвым продлением). Хендлер сам объяснит, что расширить нельзя.
        if str(app_conf.get('device_upgrade_enabled', '0')) == '1':
            return btn('btn_device_upgrade', callback_data='device_upgrade_start')
        return None

    if key == 'btn_referral':
        if str(app_conf.get('referral_program_enabled', '1')) != '1':
            return None
        return btn('btn_referral', callback_data='referral_program')

    if key == 'btn_partner_program':
        if not user_id:
            return None
        try:
            user_data = await get_user(user_id)
            user_flag = None
            if user_data:
                user_flag = dict(user_data).get('show_partner_program_button')
            if user_flag == '':
                user_flag = None
            if user_flag in ('1', 1):
                allowed = True
            elif user_flag in ('0', 0):
                allowed = False
            else:
                allowed = str(app_conf.get('show_partner_program_button', '1')).lower() in ('1', 'true', 'yes')
            if allowed:
                return btn('btn_partner_program', callback_data='partner_program')
        except Exception:
            pass
        return None
    if key == 'btn_support':
        return btn('btn_support', callback_data='support')
    if key == 'btn_about_service':
        return btn('btn_about_service', callback_data='about_service')

    if key == 'btn_bot_custom_url':
        custom_url = (app_conf.get('bot_custom_url') or '').strip()
        if custom_url:
            return btn('btn_bot_custom_url', url=custom_url)
        return None

    if key == 'btn_bot_channel':
        channel_link = (app_conf.get('bot_channel_link') or '').strip()
        if channel_link:
            return btn('btn_bot_channel', url=channel_link)
        return None

    return None


CONNECT_BUTTON_KEYS = frozenset({'btn_connect', 'btn_connect2', 'btn_iphone', 'btn_android'})


async def build_connect_keyboard_markup(sub_uuid: str | None = None):
    """Inline-клавиатура «Подключение» — как в главном меню (раскладка + тумблеры)."""
    connect_urls = _connect_urls(sub_uuid)

    layout = parse_main_menu_layout(app_conf.get(MAIN_MENU_LAYOUT_SETTING, ''))
    builder = InlineKeyboardBuilder()
    for row_keys in layout:
        row_buttons = []
        for key in row_keys:
            if key not in CONNECT_BUTTON_KEYS:
                continue
            b = await _resolve_main_menu_button(
                key,
                user_id=None,
                has_active_sub=True,
                sub_uuid=sub_uuid,
                connect_urls=connect_urls,
            )
            if b is not None:
                row_buttons.append(b)
        if row_buttons:
            builder.row(*row_buttons)
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()


async def get_main_keyboard(is_trial_available: bool, has_active_sub: bool, sub_uuid: str = None, user_id: int = None):
    from loguru import logger
    logger.info(f"[KEYBOARDS MAIN] Функция вызвана: user_id={user_id}, has_active_sub={has_active_sub}, is_trial_available={is_trial_available}")

    builder = InlineKeyboardBuilder()

    connect_urls = _connect_urls(sub_uuid)

    layout = parse_main_menu_layout(app_conf.get(MAIN_MENU_LAYOUT_SETTING, ''))

    layout_has_devices = any('btn_my_devices' in row_keys for row_keys in layout)
    devices_shown = False

    for row_keys in layout:
        row_buttons = []
        for key in row_keys:
            b = await _resolve_main_menu_button(key, user_id=user_id,
                has_active_sub=has_active_sub, sub_uuid=sub_uuid, connect_urls=connect_urls)
            if b is not None:
                row_buttons.append(b)
                if key == 'btn_my_devices':
                    devices_shown = True
        if row_buttons:
            builder.row(*row_buttons)

    # Старые раскладки держат только «Личный кабинет» — устройства всё равно на главной
    if not layout_has_devices and not devices_shown:
        b = await _resolve_main_menu_button(
            'btn_my_devices',
            user_id=user_id,
            has_active_sub=has_active_sub,
            sub_uuid=sub_uuid,
            connect_urls=connect_urls,
        )
        if b is not None:
            builder.row(b)

    return builder.as_markup()

def get_payment_keyboard(payment_id: str, payment_url: str):
    builder = InlineKeyboardBuilder()
    builder.row(btn('btn_payment_pay_link', url=payment_url))
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()

def get_back_to_main_keyboard():
    builder = InlineKeyboardBuilder()
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()

def get_success_with_referral_keyboard():
    builder = InlineKeyboardBuilder()
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()

def get_about_service_keyboard():
    """Клавиатура страницы «О сервисе».
    Содержит ссылки на пользовательское соглашение и политику конфиденциальности.
    """
    builder = InlineKeyboardBuilder()

    user_agreement_link = (app_conf.get('web_user_agreement_link') or '').strip()
    privacy_policy_link = (app_conf.get('web_privacy_policy_link') or '').strip()
    if user_agreement_link:
        builder.row(btn('btn_user_agreement', url=user_agreement_link))
    if privacy_policy_link:
        builder.row(btn('btn_privacy_policy', url=privacy_policy_link))

    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()


def get_cryptobot_payment_keyboard(payment_url: str, invoice_id: int):
    builder = InlineKeyboardBuilder()
    builder.row(btn('btn_payment_pay_link', url=payment_url))
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()

def get_yoomoney_payment_keyboard(payment_url: str, payment_id: str):
    builder = InlineKeyboardBuilder()
    builder.row(btn('btn_payment_pay_link', url=payment_url))
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    return builder.as_markup()

def get_captcha_keyboard(correct_answer: str, wrong_answers: list):
    """
    Создает клавиатуру с вариантами ответов для защиты от ботов.
    correct_answer: правильный ответ
    wrong_answers: список неправильных ответов
    """
    builder = InlineKeyboardBuilder()

    all_answers = [correct_answer] + wrong_answers
    import random
    random.shuffle(all_answers)

    for answer in all_answers:
        builder.row(InlineKeyboardButton(
            text=answer,
            callback_data=f"captcha_answer_{answer}"
        ))

    return builder.as_markup()
