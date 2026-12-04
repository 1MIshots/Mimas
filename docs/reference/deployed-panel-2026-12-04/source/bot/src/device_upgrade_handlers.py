"""
Хендлеры бота для платного расширения лимита устройств.

Поток:
    [Главное меню] «📱 Расширить лимит устройств»
        → device_upgrade_start
            → Карточка с вариантами лимита (кнопки)
        → device_upgrade_select:{new_limit}
            → Предпросмотр (лимит, дата подписки, цена) + выбор провайдера
        → device_upgrade_pay:{provider}:{new_limit}
            → Создание платежа (YooKassa, Platega, Wata, YooMoney, CryptoBot, TG Stars)
            → Кнопка перехода к оплате (btn_payment_pay_link из реестра)

После успешной оплаты лимит применяется в process_successful_payment (main.py),
ветка payment_type == 'device_limit_upgrade'.

Понижение (бесплатно, не ниже trial_limit_ip):
    device_upgrade_start → «Уменьшить лимит» → device_downgrade_start
        → device_downgrade_select:{n} → device_downgrade_apply:{n}
        занятые HWID > n → «Мои устройства»; иначе успех + «Продлить» / «На главную».
"""
from __future__ import annotations

import asyncio
import json
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, LabeledPrice
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app_config import app_conf
from button_helpers import btn, page_nav_row
import keyboards
from src.texts import (
    txt_device_upgrade_select,
    txt_device_upgrade_confirm,
    txt_device_upgrade_payment,
    txt_device_upgrade_reason,
    device_upgrade_reason_setting_key,
    txt_device_downgrade_select,
    txt_device_downgrade_confirm,
    txt_device_downgrade_busy,
    txt_device_downgrade_done,
    txt_device_downgrade_reason,
)
from src.device_upgrade_service import (
    calculate_upgrade_price,
    get_available_options,
    build_payment_metadata,
    get_monthly_price_for_limit,
    can_offer_downgrade,
    get_downgrade_options,
    calculate_downgrade,
    apply_downgrade,
    is_downgrade_enabled,
)

logger = logging.getLogger(__name__)

# Сколько вариантов лимита на одном экране (остальные — стрелками).
_LIMIT_PAGE_SIZE = 5


def _device_upgrade_error_text(reason: str) -> str:
    key = device_upgrade_reason_setting_key(reason or 'no_options')
    return f"❌ {txt_device_upgrade_reason(reason or 'no_options', template=app_conf.get(key))}"


def _back_kbd() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn('btn_back_to_main', callback_data='back_to_main')
    ]])


def _error_kbd(reason: str, *, offer_downgrade: bool = False) -> InlineKeyboardMarkup:
    """К ошибкам про подписку — продлить, уменьшить лимит (если можно), назад."""
    rows = []
    if reason in ('no_active_REDACTED_CONFIG_VALUE', 'too_few_days_left'):
        rows.append([btn('btn_renew_sub', callback_data='renew_choose_payment')])
    if offer_downgrade:
        rows.append([btn('btn_device_downgrade', callback_data='device_downgrade_start')])
    rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_price(price: float, currency: str = 'RUB') -> str:
    try:
        v = float(price)
        if v.is_integer():
            return f"{int(v)} ₽" if currency == 'RUB' else f"{int(v)} {currency}"
        return f"{v:.2f} ₽" if currency == 'RUB' else f"{v:.2f} {currency}"
    except Exception:
        return f"{price} {currency}"


def _plural_devices(n: int) -> str:
    """Склонение слова 'устройство' для русского языка."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return 'устройство'
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return 'устройства'
    return 'устройств'


def _plural_days(n: int) -> str:
    """Склонение слова 'день' для русского языка."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return 'день'
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return 'дня'
    return 'дней'


def _format_gb_amount(gb: float) -> str:
    """Человекочитаемое число GB без лишних нулей."""
    try:
        v = float(gb)
    except (TypeError, ValueError):
        return ''
    if v <= 0:
        return ''
    if v == int(v):
        return str(int(v))
    return f"{v:.1f}"


def _format_monthly_subscription_block(monthly: dict) -> str:
    """Блок «Подписка далее» для Telegram (HTML)."""
    m_days = int(monthly.get('days') or 0)
    price = monthly.get('price')
    if m_days <= 0 or not price:
        return ''

    price_str = _format_price(price)
    m_traffic_gb = float(monthly.get('traffic_gb') or 0)
    gb_str = _format_gb_amount(m_traffic_gb)

    period_line = f"<b>{price_str}</b> за {m_days} {_plural_days(m_days)}"
    if gb_str:
        inner = (
            f"{period_line}\n"
            f"📊 <b>{gb_str} GB</b> трафика"
        )
    else:
        inner = period_line

    return f"📆 <b>Подписка далее</b>\n<blockquote>{inner}</blockquote>\n"


def _enabled_rub_methods() -> set[str]:
    methods: set[str] = set()
    if str(app_conf.get('show_payment_yookassa', '1')) == '1' \
            and app_conf.get('yookassa_shop_id') and app_conf.get('yookassa_secret_key'):
        methods.add('yookassa')
    if str(app_conf.get('show_payment_platega', '1')) == '1' \
            and app_conf.get('platega_merchant_id') and app_conf.get('platega_api_secret'):
        methods.add('platega')
    if str(app_conf.get('show_payment_paydex', '0')) == '1' \
            and app_conf.get('paydex_secret_key') and app_conf.get('paydex_webhook_secret'):
        methods.add('paydex')
    if str(app_conf.get('show_payment_wata', '1')) == '1' and app_conf.get('REDACTED_CONFIG_VALUE'):
        methods.add('wata')
    if str(app_conf.get('show_payment_wata2', '0')) == '1' and app_conf.get('REDACTED_CONFIG_VALUE'):
        methods.add('wata2')
    if str(app_conf.get('show_payment_yoomoney', '1')) == '1' and app_conf.get('yoomoney_account'):
        methods.add('yoomoney')
    return methods


async def _monthly_subscription_line(new_limit: int) -> str:
    """Стоимость следующего продления с новым лимитом — как в увеличении."""
    try:
        monthly = await get_monthly_price_for_limit(int(new_limit or 0), _enabled_rub_methods())
    except Exception as e:
        logger.debug(f"[DEVICE_LIMIT] monthly tariff lookup failed: {e}")
        return ''
    if monthly and monthly.get('price'):
        return _format_monthly_subscription_block(monthly)
    return ''


# ────────────────────────────────────────────────────────────────────────────
# Шаг 1. Карточка выбора нового лимита
# ────────────────────────────────────────────────────────────────────────────

def _parse_limit_page(callback_data: str | None) -> int:
    """Страница из device_upgrade_page:N, иначе 0."""
    data = callback_data or ''
    if not data.startswith('device_upgrade_page:'):
        return 0
    try:
        return max(0, int(data.split(':', 1)[1]))
    except (ValueError, IndexError):
        return 0


_app_only_renderer = None


async def _show_app_only_instead_of_upgrade(query: CallbackQuery) -> bool:
    """В режиме «Оплата только через приложение» апгрейд лимита в боте не продаём.

    Бесплатное уменьшение лимита остаётся кнопкой на том же экране.
    """
    if _app_only_renderer is None or str(app_conf.get('payment_app_only_enabled', '0')) != '1':
        return False
    rows: list[list] = []
    if is_downgrade_enabled():
        try:
            dd = await get_downgrade_options(query.from_user.id)
            if dd.get('allowed') or can_offer_downgrade(int(dd.get('old_limit') or 0)):
                rows.append([btn('btn_device_downgrade', callback_data='device_downgrade_start')])
        except Exception as e:
            logger.debug(f"[DEVICE_UPGRADE] app_only downgrade check: {e}")
    await _app_only_renderer(query, extra_rows=rows)
    return True


async def cmd_device_upgrade_start(query: CallbackQuery):
    if await _show_app_only_instead_of_upgrade(query):
        return
    user_id = query.from_user.id
    info = await get_available_options(user_id)
    dd = await get_downgrade_options(user_id)
    reason = info.get('reason')
    need_renew = reason in ('too_few_days_left', 'no_active_REDACTED_CONFIG_VALUE')
    # Увеличение может быть закрыто (истекла подписка / мало дней), а уменьшить
    # всё равно нужно — иначе клиент не снизит лимит перед более дешёвым продлением.
    offer_downgrade = is_downgrade_enabled() and (
        (not info.get('allowed'))
        or bool(dd.get('allowed'))
        or can_offer_downgrade(int(dd.get('old_limit') or info.get('old_limit') or 0))
    )

    logger.info(
        "[DEVICE_UPGRADE] start user=%s allowed=%s reason=%s downgrade=%s "
        "dd_allowed=%s old=%s/%s",
        user_id, info.get('allowed'), reason, offer_downgrade,
        dd.get('allowed'), info.get('old_limit'), dd.get('old_limit'),
    )

    if not info['allowed'] and not offer_downgrade:
        await query.message.edit_text(
            _device_upgrade_error_text(reason or 'no_options'),
            reply_markup=_error_kbd(reason or 'no_options', offer_downgrade=False),
        )
        await query.answer()
        return

    options = info['options'] if info['allowed'] else []
    total = len(options)
    max_page = max(0, (total - 1) // _LIMIT_PAGE_SIZE) if total else 0
    page = min(_parse_limit_page(query.data), max_page)
    chunk = options[page * _LIMIT_PAGE_SIZE:(page + 1) * _LIMIT_PAGE_SIZE]
    cur_limit = int(info.get('old_limit') or dd.get('old_limit') or 0)
    days_left = int(info.get('days_left', 0))
    end_date = info.get('REDACTED_CONFIG_VALUE_end_date') or '—'

    builder = InlineKeyboardBuilder()
    for opt in chunk:
        new_limit = int(opt['new_limit'])
        builder.row(btn(
            'btn_device_upgrade_option',
            callback_data=f"device_upgrade_select:{new_limit}",
            text_vars={
                'new_limit': str(new_limit),
                'new_limit_word': _plural_devices(new_limit),
                'old_limit': str(cur_limit),
                'added': str(max(0, new_limit - cur_limit)),
                'price': _format_price(opt['price']),
                'days_left': str(days_left),
            },
        ))

    if max_page > 0:
        builder.row(*page_nav_row(
            f'device_upgrade_page:{page - 1}',
            f'device_upgrade_page:{page + 1}',
        ))

    if need_renew:
        builder.row(btn('btn_renew_sub', callback_data='renew_choose_payment'))
    if offer_downgrade:
        builder.row(btn('btn_device_downgrade', callback_data='device_downgrade_start'))
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))

    cur_limit_str = (
        f"{cur_limit} {_plural_devices(cur_limit)}" if cur_limit > 0 else "∞"
    )
    if need_renew:
        extra = (
            '\n\nУменьшить лимит можно кнопкой ниже — это бесплатно.'
            if offer_downgrade else ''
        )
        reason_key = device_upgrade_reason_setting_key(reason or 'too_few_days_left')
        reason_text = txt_device_upgrade_reason(
            reason or 'too_few_days_left',
            template=app_conf.get(reason_key),
        )
        text = (
            f"📱 <b>Лимит устройств</b>\n\n"
            f"📊 Текущий лимит: <b>{cur_limit_str}</b>\n"
            f"📅 Подписка до: <b>{end_date}</b>\n"
            f"⏳ Осталось: <b>{days_left} {_plural_days(days_left)}</b>\n\n"
            f"❌ <b>Увеличение лимита недоступно</b>\n"
            f"{reason_text}"
            f"{extra}"
        )
    else:
        text = txt_device_upgrade_select(
            current_limit=cur_limit_str,
            subscription_end_date=end_date,
            days_left=days_left,
            days_left_word=_plural_days(days_left),
            template=app_conf.get('text_device_upgrade_select'),
        )
    try:
        await query.message.edit_text(
            text,
            reply_markup=builder.as_markup(),
            parse_mode='HTML',
            disable_web_page_preview=True,
        )
    except Exception as e:
        # Та же страница / край списка — Telegram «message is not modified».
        logger.debug(f"[DEVICE_UPGRADE] edit_text page={page}: {e}")
    await query.answer()


# ────────────────────────────────────────────────────────────────────────────
# Шаг 2. Предпросмотр и выбор способа оплаты
# ────────────────────────────────────────────────────────────────────────────

async def cmd_device_upgrade_select(query: CallbackQuery):
    if await _show_app_only_instead_of_upgrade(query):
        return
    user_id = query.from_user.id
    try:
        new_limit = int(query.data.split(':', 1)[1])
    except (ValueError, IndexError):
        await query.answer('Некорректный лимит.', show_alert=True)
        return

    calc = await calculate_upgrade_price(user_id, new_limit)
    if not calc['allowed']:
        reason = calc.get('reason') or 'no_options'
        await query.message.edit_text(
            _device_upgrade_error_text(reason),
            reply_markup=_error_kbd(reason, offer_downgrade=can_offer_downgrade(int(calc.get('old_limit') or 0))),
        )
        await query.answer()
        return

    # Доступные провайдеры
    show_yookassa = str(app_conf.get('show_payment_yookassa', '1')) == '1' \
        and bool(app_conf.get('yookassa_shop_id')) and bool(app_conf.get('yookassa_secret_key'))
    show_platega = str(app_conf.get('show_payment_platega', '1')) == '1' \
        and bool(app_conf.get('platega_merchant_id')) and bool(app_conf.get('platega_api_secret'))
    show_cryptobot = str(app_conf.get('show_payment_cryptobot', '1')) == '1' \
        and bool(app_conf.get('cryptobot_token'))
    # TG Stars (XTR) — provider_token НЕ требуется (с осени 2024 Telegram
    # принимает Stars напрямую), поэтому проверяем только флаг показа.
    show_tgstar = str(app_conf.get('show_payment_tgstar', '1')) == '1'
    # Wata: достаточно access_token; terminal_public_id опционален.
    show_wata = str(app_conf.get('show_payment_wata', '1')) == '1' \
        and bool(app_conf.get('REDACTED_CONFIG_VALUE'))
    show_yoomoney = str(app_conf.get('show_payment_yoomoney', '1')) == '1' \
        and bool(app_conf.get('yoomoney_account'))

    builder = InlineKeyboardBuilder()
    from payment_methods import build_bot_payment_keyboard_rows

    def _upgrade_cb(mid: str):
        return f"device_upgrade_pay:{mid}:{new_limit}"

    pay_rows = build_bot_payment_keyboard_rows(
        _upgrade_cb, exclude=frozenset({'promo', 'manual'}),
    )
    if not pay_rows:
        await query.message.edit_text(
            _device_upgrade_error_text('no_payment_methods'),
            reply_markup=_back_kbd(),
        )
        await query.answer()
        return

    for row in pay_rows:
        builder.row(*row)

    builder.row(btn('btn_back', callback_data='device_upgrade_start'))

    days_left = int(calc.get('days_left') or 0)
    new_limit_word = _plural_devices(calc['new_limit'])

    # «Подписка далее»: стоимость продления с новым лимитом (включённые RUB-методы).
    monthly_line = await _monthly_subscription_line(calc['new_limit'])

    text = txt_device_upgrade_confirm(
        old_limit=calc['old_limit'],
        new_limit=calc['new_limit'],
        new_limit_word=new_limit_word,
        subscription_end_date=calc['REDACTED_CONFIG_VALUE_end_date'],
        price=_format_price(calc['price']),
        days_left=days_left,
        days_left_word=_plural_days(days_left),
        monthly_line=monthly_line,
        template=app_conf.get('text_device_upgrade_confirm'),
    )
    await query.message.edit_text(
        text,
        reply_markup=builder.as_markup(),
        parse_mode='HTML',
        disable_web_page_preview=True,
    )
    await query.answer()


# ────────────────────────────────────────────────────────────────────────────
# Шаг 3. Создание платежа
# ────────────────────────────────────────────────────────────────────────────

async def cmd_device_upgrade_pay(query: CallbackQuery, bot: Bot):
    if await _show_app_only_instead_of_upgrade(query):
        return
    user_id = query.from_user.id
    # Поддерживаемые форматы (v2 — единый):
    #   device_upgrade_pay:yookassa:{new_limit}
    #   device_upgrade_pay:platega:{new_limit}
    #   device_upgrade_pay:yoomoney:{new_limit}
    # Для обратной совместимости поддерживаем legacy:
    #   device_upgrade_pay:platega:{method_id}:{new_limit}
    try:
        parts = query.data.split(':')
        provider = parts[1]
        # new_limit всегда последний компонент
        new_limit = int(parts[-1])
    except (ValueError, IndexError):
        await query.answer('Некорректные данные.', show_alert=True)
        return

    from payment_methods import is_payment_method_available
    if not is_payment_method_available(provider):
        await query.answer('Этот способ оплаты больше недоступен.', show_alert=True)
        return

    # Перепроверяем расчёт перед созданием платежа (чтобы не было «фантомных» цен)
    calc = await calculate_upgrade_price(user_id, new_limit)
    if not calc['allowed']:
        reason = calc.get('reason') or 'no_options'
        await query.message.edit_text(
            _device_upgrade_error_text(reason),
            reply_markup=_error_kbd(reason),
        )
        await query.answer()
        return

    upgrade_meta = build_payment_metadata(user_id, new_limit, calc)

    bot_username = (await bot.get_me()).username
    return_url = f"https://t.me/{bot_username}"

    payment_id = None
    pay_url = None

    if provider == 'yookassa':
        shop_id = app_conf.get('yookassa_shop_id')
        secret = app_conf.get('yookassa_secret_key')
        if not shop_id or not secret:
            await query.message.edit_text(
                "❌ YooKassa не настроена. Обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return

        from src.pay import create_yookassa_payment_device_upgrade
        result = await create_yookassa_payment_device_upgrade(
            shop_id=str(shop_id),
            secret_key=str(secret),
            user_id=user_id,
            new_limit=new_limit,
            upgrade_meta=upgrade_meta,
            return_url=return_url,
        )
        if result:
            payment_id, pay_url = result

    elif provider == 'platega':
        merchant_id = app_conf.get('platega_merchant_id')
        api_secret = app_conf.get('platega_api_secret')
        if not merchant_id or not api_secret:
            await query.message.edit_text(
                "❌ Platega не настроена. Обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return

        from src.pay import create_platega_payment_device_upgrade
        result = await create_platega_payment_device_upgrade(
            merchant_id=str(merchant_id),
            api_secret=str(api_secret),
            user_id=user_id,
            new_limit=new_limit,
            upgrade_meta=upgrade_meta,
            return_url=return_url,
        )
        if result:
            payment_id, pay_url = result

    elif provider == 'paydex':
        secret_key = (app_conf.get('paydex_secret_key') or '').strip()
        if not secret_key:
            await query.message.edit_text(
                "❌ Paydex не настроена. Обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return
        from src.pay import create_paydex_payment_device_upgrade
        result = await create_paydex_payment_device_upgrade(
            secret_key,
            user_id=user_id,
            new_limit=new_limit,
            upgrade_meta=upgrade_meta,
            return_url=return_url,
        )
        if result:
            payment_id, pay_url = result

    elif provider in ('wata', 'wata2'):
        from src.pay.wata import get_wata_creds, resolve_wata_channel
        ch = resolve_wata_channel(provider)
        access_token, terminal_public_id = get_wata_creds(provider)
        if not access_token:
            await query.message.edit_text(
                f"❌ {ch['label']} не настроена. Обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return

        from src.pay import create_wata_payment_device_upgrade
        result = await create_wata_payment_device_upgrade(
            access_token=str(access_token),
            user_id=user_id,
            new_limit=new_limit,
            upgrade_meta=upgrade_meta,
            return_url=return_url,
            terminal_public_id=str(terminal_public_id),
            channel=provider,
        )
        if result:
            payment_id, pay_url = result

    elif provider == 'yoomoney':
        account = app_conf.get('yoomoney_account')
        if not account:
            await query.message.edit_text(
                "❌ YooMoney не настроен. Обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return

        from src.pay import create_yoomoney_quickpay_device_upgrade
        yoomoney_meta = dict(upgrade_meta)
        yoomoney_meta['registration_type'] = 'bot'
        result = await create_yoomoney_quickpay_device_upgrade(
            account=str(account),
            user_id=user_id,
            new_limit=new_limit,
            upgrade_meta=yoomoney_meta,
        )
        if not result:
            await query.message.edit_text(
                "❌ Не удалось создать платёж. Попробуйте позже или обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return

        payment_id, pay_url = result
        new_limit_word = _plural_devices(calc['new_limit'])
        text = txt_device_upgrade_payment(
            old_limit=calc['old_limit'],
            new_limit=calc['new_limit'],
            new_limit_word=new_limit_word,
            price=_format_price(calc['price']),
            template=app_conf.get('text_device_upgrade_payment'),
        )
        await query.message.edit_text(
            text,
            reply_markup=keyboards.get_yoomoney_payment_keyboard(pay_url, payment_id),
            parse_mode='HTML',
            disable_web_page_preview=True,
        )
        await query.answer()
        logger.info(
            f"[DEVICE_UPGRADE] user={user_id} created YooMoney payment: "
            f"{payment_id} for limit {calc['old_limit']}->{new_limit} = {calc['price']}₽"
        )
        return

    elif provider == 'cryptobot':
        token = app_conf.get('cryptobot_token')
        if not token:
            await query.message.edit_text(
                "❌ CryptoBot не настроен. Обратитесь в поддержку.",
                reply_markup=_back_kbd(),
            )
            await query.answer()
            return

        from src.pay import create_cryptobot_invoice_device_upgrade
        result = await create_cryptobot_invoice_device_upgrade(
            token=str(token),
            user_id=user_id,
            new_limit=new_limit,
            upgrade_meta=upgrade_meta,
            return_url=return_url,
        )
        if result:
            payment_id, pay_url, payload_str = result

    elif provider == 'tgstar':
        # Для XTR provider_token не нужен — передаём пустую строку.
        provider_token = app_conf.get('tgstar_provider_token') or ''

        from src.pay import rub_to_stars
        rub_amount = float(upgrade_meta.get('price') or 0)
        stars_amount = rub_to_stars(rub_amount, app_conf)
        rub_str = int(rub_amount) if rub_amount == int(rub_amount) else f"{rub_amount:.2f}"

        # Кодируем metadata в payload — потребуется в process_tgstar_payment
        # для применения upgrade'а после успешной оплаты.
        tg_payload = json.dumps({
            'op': 'device_upgrade',
            'user_id': user_id,
            'new_limit': new_limit,
            'price': rub_amount,
        }, ensure_ascii=False)
        # Telegram-инвойс ограничивает payload 128 байтами — оборачиваем в
        # короткую строку с маркером, расшифровка идёт по содержимому.
        payload_short = f"tgstar_device_upgrade:{user_id}:{new_limit}"

        try:
            await query.message.delete()
        except Exception:
            pass

        await bot.send_invoice(
            chat_id=user_id,
            title=f"Расширение лимита до {new_limit} устр.",
            description=(
                f"Новый лимит устройств: {new_limit}\n\n"
                f"{rub_str} ₽ ≈ {stars_amount} ⭐"
            ),
            payload=payload_short,
            provider_token=str(provider_token),
            currency='XTR',
            prices=[LabeledPrice(label=f"Лимит {new_limit} устр.", amount=stars_amount)],
            start_parameter='device_upgrade',
        )
        await bot.send_message(
            chat_id=user_id,
            text=(
                "⬆️ Счёт для оплаты создан.\n\n"
                "Если передумали — нажмите кнопку ниже, чтобы вернуться."
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_back', callback_data='device_upgrade_start')],
            ]),
        )
        await query.answer()
        logger.info(
            f"[DEVICE_UPGRADE] user={user_id} TG Star invoice sent, "
            f"new_limit={new_limit}, {rub_str}₽ → {stars_amount}⭐"
        )
        # Возврат — пометить, что для tgstar инвойс уже отправлен, дальнейшая
        # логика с pay_url не нужна. Применение лимита — в process_tgstar_payment.
        _ = tg_payload  # для совместимости/будущих расширений
        return

    else:
        await query.answer('Неизвестный способ оплаты.', show_alert=True)
        return

    if not pay_url:
        await query.message.edit_text(
            "❌ Не удалось создать платёж. Попробуйте позже или обратитесь в поддержку.",
            reply_markup=_back_kbd(),
        )
        await query.answer()
        return

    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_payment_pay_link', url=pay_url)],
        [btn('btn_back_to_main', callback_data='back_to_main')],
    ])
    new_limit_word = _plural_devices(calc['new_limit'])

    text = txt_device_upgrade_payment(
        old_limit=calc['old_limit'],
        new_limit=calc['new_limit'],
        new_limit_word=new_limit_word,
        price=_format_price(calc['price']),
        template=app_conf.get('text_device_upgrade_payment'),
    )

    # Пользовательское соглашение — показываем только если ссылка задана в настройках.
    agreement_link = (app_conf.get('web_user_agreement_link', '') or '').strip()
    if agreement_link:
        agreement_text = app_conf.get(
            'btn_user_agreement', '📄 Пользовательское соглашение'
        ) or '📄 Пользовательское соглашение'
        # html.escape нужен, чтобы кавычки/амперсанды в URL не сломали Telegram-парсер.
        import html as _html
        safe_url = _html.escape(agreement_link, quote=True)
        safe_text = _html.escape(agreement_text)
        text += (
            "\n\n<blockquote>"
            f"<i>💳 Расширяя лимит, вы принимаете</i> "
            f"<a href=\"{safe_url}\">{safe_text}</a>"
            "</blockquote>"
        )

    try:
        await query.message.edit_text(
            text,
            reply_markup=kbd,
            parse_mode='HTML',
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.warning(f"[DEVICE_UPGRADE] не удалось отредактировать сообщение: {e}")
    await query.answer()
    logger.info(
        f"[DEVICE_UPGRADE] user={user_id} created payment via {provider}: "
        f"{payment_id} for limit {calc['old_limit']}->{new_limit} = {calc['price']}₽"
    )


# ────────────────────────────────────────────────────────────────────────────
# Понижение лимита (бесплатно, не ниже trial_limit_ip)
# ────────────────────────────────────────────────────────────────────────────

def _parse_downgrade_page(callback_data: str | None) -> int:
    data = callback_data or ''
    if not data.startswith('device_downgrade_page:'):
        return 0
    try:
        return max(0, int(data.split(':', 1)[1]))
    except (ValueError, IndexError):
        return 0


def _downgrade_error_text(reason: str) -> str:
    return f"❌ {txt_device_downgrade_reason(reason or 'invalid_new_limit')}"


def _current_limit_str(old_limit: int) -> str:
    if old_limit > 0:
        return f"{old_limit} {_plural_devices(old_limit)}"
    return "∞"


async def cmd_device_downgrade_start(query: CallbackQuery):
    user_id = query.from_user.id
    info = await get_downgrade_options(user_id)
    if not info['allowed']:
        await query.message.edit_text(
            _downgrade_error_text(info.get('reason') or 'at_min_limit'),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_back', callback_data='device_upgrade_start')],
                [btn('btn_back_to_main', callback_data='back_to_main')],
            ]),
        )
        await query.answer()
        return

    options = info['options']
    total = len(options)
    max_page = max(0, (total - 1) // _LIMIT_PAGE_SIZE)
    page = min(_parse_downgrade_page(query.data), max_page)
    chunk = options[page * _LIMIT_PAGE_SIZE:(page + 1) * _LIMIT_PAGE_SIZE]

    builder = InlineKeyboardBuilder()
    old_limit = int(info.get('old_limit') or 0)
    for opt in chunk:
        new_limit = int(opt['new_limit'])
        builder.row(btn(
            'btn_device_downgrade_option',
            callback_data=f"device_downgrade_select:{new_limit}",
            text_vars={
                'new_limit': str(new_limit),
                'new_limit_word': _plural_devices(new_limit),
                'old_limit': str(old_limit),
                'old_limit_word': _plural_devices(old_limit) if old_limit > 0 else '',
                'removed': str(max(0, old_limit - new_limit)),
            },
        ))
    if max_page > 0:
        builder.row(*page_nav_row(
            f'device_downgrade_page:{page - 1}',
            f'device_downgrade_page:{page + 1}',
        ))
    builder.row(btn('btn_back', callback_data='device_upgrade_start'))

    text = txt_device_downgrade_select(
        current_limit=_current_limit_str(info['old_limit']),
        min_limit=info['min_limit'],
        template=app_conf.get('text_device_downgrade_select'),
    )
    try:
        await query.message.edit_text(
            text,
            reply_markup=builder.as_markup(),
            parse_mode='HTML',
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.debug(f"[DEVICE_DOWNGRADE] edit_text page={page}: {e}")
    await query.answer()


async def cmd_device_downgrade_select(query: CallbackQuery):
    user_id = query.from_user.id
    try:
        new_limit = int(query.data.split(':', 1)[1])
    except (ValueError, IndexError):
        await query.answer('Некорректный лимит.', show_alert=True)
        return

    calc = await calculate_downgrade(user_id, new_limit)
    if not calc['allowed']:
        await query.message.edit_text(
            _downgrade_error_text(calc.get('reason') or 'invalid_new_limit'),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_back', callback_data='device_downgrade_start')],
            ]),
        )
        await query.answer()
        return

    text = txt_device_downgrade_confirm(
        old_limit=calc['old_limit'],
        new_limit=calc['new_limit'],
        new_limit_word=_plural_devices(calc['new_limit']),
        monthly_line=await _monthly_subscription_line(calc['new_limit']),
        template=app_conf.get('text_device_downgrade_confirm'),
    )
    await query.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn('btn_device_downgrade_apply', callback_data=f'device_downgrade_apply:{new_limit}')],
            [btn('btn_back', callback_data='device_downgrade_start')],
        ]),
        parse_mode='HTML',
        disable_web_page_preview=True,
    )
    await query.answer()


async def cmd_device_downgrade_apply(query: CallbackQuery):
    user_id = query.from_user.id
    try:
        new_limit = int(query.data.split(':', 1)[1])
    except (ValueError, IndexError):
        await query.answer('Некорректный лимит.', show_alert=True)
        return

    result = await apply_downgrade(user_id, new_limit)
    if result.get('reason') == 'devices_busy':
        text = txt_device_downgrade_busy(
            new_limit=result['new_limit'],
            occupied=int(result.get('occupied') or 0),
            template=app_conf.get('text_device_downgrade_busy'),
        )
        await query.message.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_my_devices', callback_data='my_devices')],
                [btn('btn_back', callback_data='device_downgrade_start')],
            ]),
            parse_mode='HTML',
            disable_web_page_preview=True,
        )
        await query.answer()
        return

    if not result.get('applied'):
        await query.message.edit_text(
            _downgrade_error_text(result.get('reason') or 'apply_failed'),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_back', callback_data='device_downgrade_start')],
                [btn('btn_back_to_main', callback_data='back_to_main')],
            ]),
        )
        await query.answer()
        return

    text = txt_device_downgrade_done(
        old_limit=result['old_limit'],
        new_limit=result['new_limit'],
        template=app_conf.get('text_device_downgrade_done'),
    )
    await query.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn('btn_renew_sub', callback_data='renew_choose_payment')],
            [btn('btn_back_to_main', callback_data='back_to_main')],
        ]),
        parse_mode='HTML',
        disable_web_page_preview=True,
    )
    await query.answer()
    logger.info(
        f"[DEVICE_DOWNGRADE] user={user_id} {result['old_limit']} -> {result['new_limit']} "
        f"occupied={result.get('occupied')}"
    )


# ────────────────────────────────────────────────────────────────────────────
# Регистрация
# ────────────────────────────────────────────────────────────────────────────

def register_device_upgrade_handlers(dp: Dispatcher, app_only_renderer=None):
    """Подключает callback'и расширения и понижения лимита устройств.

    app_only_renderer(query, extra_rows=...) — экран «Оплата только через приложение» из main.py.
    """
    global _app_only_renderer
    _app_only_renderer = app_only_renderer
    dp.callback_query.register(cmd_device_upgrade_start, F.data == 'device_upgrade_start')
    dp.callback_query.register(cmd_device_upgrade_start, F.data.startswith('device_upgrade_page:'))
    dp.callback_query.register(cmd_device_upgrade_select, F.data.startswith('device_upgrade_select:'))
    dp.callback_query.register(cmd_device_upgrade_pay, F.data.startswith('device_upgrade_pay:'))
    dp.callback_query.register(cmd_device_downgrade_start, F.data == 'device_downgrade_start')
    dp.callback_query.register(cmd_device_downgrade_start, F.data.startswith('device_downgrade_page:'))
    dp.callback_query.register(cmd_device_downgrade_select, F.data.startswith('device_downgrade_select:'))
    dp.callback_query.register(cmd_device_downgrade_apply, F.data.startswith('device_downgrade_apply:'))
