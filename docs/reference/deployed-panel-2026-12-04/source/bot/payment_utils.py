"""
Общие утилиты создания платежей — используются  веб-сайтом.
"""
# ─── Стандартная библиотека ──────────────────────────────────────────────────
import asyncio
import json
import logging
import math
import uuid as _uuid
from typing import Optional

# ─── Сторонние библиотеки ────────────────────────────────────────────────────
import httpx
from yookassa import Configuration, Payment
from yookassa.domain.request.payment_request_builder import PaymentRequestBuilder

# ─── Локальные модули ────────────────────────────────────────────────────────
import db_helpers

logger = logging.getLogger(__name__)


# ─── CryptoBot и TG Stars: цены всегда в RUB ─────────────────────────────────
#
# Цены тарифов CryptoBot/TG Star хранятся ТОЛЬКО в рублях. Поле
# `tariffs.currency` в этих случаях декоративное — реальная конвертация:
#   • CryptoBot: fiat-инвойс (currency_type='fiat', fiat='RUB'), CryptoBot
#     сам пересчитает в крипту по своему курсу.
#   • TG Stars: ручная конвертация RUB → ⭐ по настройке `tgstar_rub_per_star`
#     (₽ за 1 ⭐).


def cryptobot_fiat_invoice_body(amount: float) -> dict:
    """Тело fiat-инвойса CryptoBot для оплаты в рублях.

    Минимальный набор полей: CryptoBot сам выберет доступные крипто-активы
    из настроек мерчанта и сконвертит по своему курсу. Передавать
    `accepted_assets` НЕ НУЖНО — это вызывает 400 Bad Request у части
    аккаунтов; пусть мерчант рулит ассетами в настройках @CryptoBot.

    Возвращает dict, который нужно объединить (через `**`) с другими полями
    инвойса (description, payload, paid_btn_*).
    """
    # CryptoBot принимает amount как строку с десятичной точкой.
    amount_str = f"{float(amount or 0):.2f}".rstrip('0').rstrip('.') or '0'
    return {
        'currency_type': 'fiat',
        'fiat': 'RUB',
        'amount': amount_str,
    }


def rub_to_stars(rub_amount: float, app_conf: dict) -> int:
    """Конвертирует ₽ в звёзды Telegram по курсу из настроек.

    Курс: `tgstar_rub_per_star` (₽ за 1 ⭐). По умолчанию 2.0 (~ актуальный курс
    Fragment ~50 stars / 1 USD ≈ 95 ₽). Округление всегда вверх до целой
    звезды — лучше получить «лишнюю копейку», чем продать в убыток.

    Минимум 1 звезда (Telegram не примет инвойс на 0 ⭐).
    """
    try:
        rate = float(app_conf.get('tgstar_rub_per_star', '2.0') or 2.0)
    except (TypeError, ValueError):
        rate = 2.0
    if rate <= 0:
        rate = 2.0

    try:
        rub = float(rub_amount or 0)
    except (TypeError, ValueError):
        rub = 0.0
    stars = int(math.ceil(rub / rate))
    return max(1, stars)


def build_payment_metadata(
    user_id: int,
    tariff_id: int,
    days: int,
    price: float,
    limit_ip: int = 0,
    registration_type: str = 'telegram',
    email: str = '',
    **extra,
) -> dict:
    """Единая структура метаданных платежа для всех каналов оплаты."""
    meta = {
        "telegram_user_id": user_id,
        "REDACTED_CONFIG_VALUE_days": days,
        "price": price,
        "limit_ip": limit_ip,
        "tariff_id": tariff_id,
        "registration_type": registration_type,
    }
    if email:
        meta["email"] = email
    meta.update(extra)
    return meta


async def create_yookassa_payment_shared(
    shop_id: str,
    secret_key: str,
    amount: float,
    currency: str,
    tariff: dict,
    user_id: int,
    return_url: str,
    registration_type: str = 'telegram',
    email: str = '',
    sbp_only: bool = False,
    **extra,
) -> Optional[tuple[str, str]]:
    """
    Создаёт платёж ЮКасса, сохраняет в БД.
    Возвращает (payment_id, confirmation_url) или None при ошибке.
    """
    try:
        Configuration.account_id = shop_id
        Configuration.secret_key = secret_key

        tariff_id = tariff['id']
        days      = int(tariff['days'])
        price_str = f"{amount:.2f}"
        idempotence = str(_uuid.uuid4())

        receipt_email = email if (email and '@' in email and not email.startswith('tg:')) else f"tg{user_id}@gmail.com"

        meta = build_payment_metadata(
            user_id=user_id,
            tariff_id=tariff_id,
            days=days,
            price=amount,
            limit_ip=int(tariff.get('limit_ip') or 0),
            registration_type=registration_type,
            email=email,
            bot_payment_uuid=idempotence,
            **extra,
        )

        builder = PaymentRequestBuilder()
        builder.set_amount({"value": price_str, "currency": currency}) \
               .set_capture(True) \
               .set_confirmation({"type": "redirect", "return_url": return_url}) \
               .set_description(f"Оплата подписки: {tariff['name']}") \
               .set_metadata(meta) \
               .set_receipt({
                   "customer": {"email": receipt_email},
                   "items": [{
                       "description": f"Подписка ({tariff['name']})",
                       "quantity": "1.00",
                       "amount": {"value": price_str, "currency": currency},
                       "vat_code": 1,
                       "payment_mode": "full_payment",
                       "payment_subject": "service",
                   }],
               })

        if sbp_only:
            try:
                builder.set_payment_method_data({"type": "sbp"})
            except Exception:
                pass

        loop = asyncio.get_event_loop()
        response = await asyncio.wait_for(
            loop.run_in_executor(None, lambda: Payment.create(builder.build(), idempotence)),
            timeout=10.0,
        )

        if not (response.confirmation and response.confirmation.confirmation_url):
            logger.error("[PAYMENT] YooKassa не вернула confirmation_url")
            return None

        await db_helpers.add_payment(
            payment_id=response.id,
            telegram_id=user_id,
            amount=amount,
            currency=currency,
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
        logger.info(f"[PAYMENT] YooKassa платёж создан: {response.id}, user={user_id}, type={registration_type}")
        return response.id, response.confirmation.confirmation_url

    except Exception as e:
        logger.error(f"[PAYMENT] YooKassa ошибка: {type(e).__name__}: {e}")
        return None


async def create_platega_payment_shared(
    merchant_id: str,
    api_secret: str,
    amount: float,
    tariff: dict,
    user_id: int,
    return_url: str,
    registration_type: str = 'telegram',
    email: str = '',
    payment_method_id: int = 2,  # deprecated: в v2 endpoint метод выбирает плательщик
    **extra,
) -> Optional[tuple[str, str]]:
    """
    Создаёт платёж Platega через v2 endpoint /v2/transaction/process.
    Метод оплаты выбирается плательщиком на странице Platega.
    Возвращает (payment_id, redirect_url) или None при ошибке.
    """
    _ = payment_method_id  # больше не используется в v2
    try:
        tariff_id = tariff['id']
        days      = int(tariff['days'])

        meta = build_payment_metadata(
            user_id=user_id,
            tariff_id=tariff_id,
            days=days,
            price=amount,
            limit_ip=int(tariff.get('limit_ip') or 0),
            registration_type=registration_type,
            email=email,
            cms_name="platega",
            **extra,
        )

        payload = {
            "paymentDetails": {"amount": amount, "currency": "RUB"},
            "description": f"Подписка: {tariff['name']}",
            "return": return_url,
            "failedUrl": return_url,
            "payload": json.dumps(meta, ensure_ascii=False),
        }

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                "https://app.platega.io/v2/transaction/process",
                headers={
                    "Content-Type": "application/json",
                    "X-MerchantId": str(merchant_id),
                    "X-Secret": str(api_secret),
                },
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        # В v2 transactionId генерирует Platega — сохраняем его как payment_id
        tx_id = data.get('transactionId') or data.get('id')
        redirect_url = data.get('url') or data.get('redirect') or data.get('paymentLink')
        if not tx_id or not redirect_url:
            logger.error(f"[PAYMENT] Platega v2 неполный ответ: {data}")
            return None

        payment_id = f"PLATEGA_{tx_id}"

        await db_helpers.add_payment(
            payment_id=payment_id,
            telegram_id=user_id,
            amount=amount,
            currency="RUB",
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
        logger.info(f"[PAYMENT] Platega v2 платёж создан: {payment_id}, user={user_id}, type={registration_type}")
        return payment_id, redirect_url

    except Exception as e:
        logger.error(f"[PAYMENT] Platega v2 ошибка: {type(e).__name__}: {e}")
        return None


async def create_yookassa_payment_device_upgrade(
    shop_id: str,
    secret_key: str,
    user_id: int,
    new_limit: int,
    upgrade_meta: dict,
    return_url: str,
    email: str = '',
) -> Optional[tuple[str, str]]:
    """
    Создаёт платёж YooKassa для расширения лимита устройств.
    upgrade_meta — результат device_upgrade_service.build_payment_metadata().
    Возвращает (payment_id, confirmation_url) или None.
    """
    try:
        Configuration.account_id = shop_id
        Configuration.secret_key = secret_key

        amount = float(upgrade_meta.get('price') or 0)
        if amount <= 0:
            logger.error(f"[PAYMENT] device_upgrade YooKassa: неверная сумма {amount}")
            return None

        currency = upgrade_meta.get('currency', 'RUB')
        price_str = f"{amount:.2f}"
        idempotence = str(_uuid.uuid4())

        receipt_email = email if (email and '@' in email and not email.startswith('tg:')) else f"tg{user_id}@gmail.com"
        description = f"Расширение лимита устройств до {new_limit}"

        # Метаданные = upgrade_meta + bot_payment_uuid
        meta = dict(upgrade_meta)
        meta['bot_payment_uuid'] = idempotence
        meta.setdefault('registration_type', 'bot')  # симметрично с website

        builder = PaymentRequestBuilder()
        builder.set_amount({"value": price_str, "currency": currency}) \
               .set_capture(True) \
               .set_confirmation({"type": "redirect", "return_url": return_url}) \
               .set_description(description) \
               .set_metadata(meta) \
               .set_receipt({
                   "customer": {"email": receipt_email},
                   "items": [{
                       "description": description,
                       "quantity": "1.00",
                       "amount": {"value": price_str, "currency": currency},
                       "vat_code": 1,
                       "payment_mode": "full_payment",
                       "payment_subject": "service",
                   }],
               })

        loop = asyncio.get_event_loop()
        response = await asyncio.wait_for(
            loop.run_in_executor(None, lambda: Payment.create(builder.build(), idempotence)),
            timeout=10.0,
        )

        if not (response.confirmation and response.confirmation.confirmation_url):
            logger.error("[PAYMENT] device_upgrade YooKassa не вернула confirmation_url")
            return None

        await db_helpers.add_payment(
            payment_id=response.id,
            telegram_id=user_id,
            amount=amount,
            currency=currency,
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
        logger.info(f"[PAYMENT] device_upgrade YooKassa создан: {response.id}, user={user_id}, new_limit={new_limit}")
        return response.id, response.confirmation.confirmation_url

    except Exception as e:
        logger.error(f"[PAYMENT] device_upgrade YooKassa ошибка: {type(e).__name__}: {e}")
        return None


async def create_platega_payment_device_upgrade(
    merchant_id: str,
    api_secret: str,
    user_id: int,
    new_limit: int,
    upgrade_meta: dict,
    return_url: str,
    payment_method_id: int = 2,  # deprecated: в v2 метод выбирает плательщик
) -> Optional[tuple[str, str]]:
    """
    Создаёт платёж Platega через v2 endpoint для расширения лимита устройств.
    Метод оплаты выбирается плательщиком на странице Platega.
    upgrade_meta — результат device_upgrade_service.build_payment_metadata().
    Возвращает (payment_id, redirect_url) или None.
    """
    _ = payment_method_id  # больше не используется в v2
    try:
        amount = float(upgrade_meta.get('price') or 0)
        if amount <= 0:
            logger.error(f"[PAYMENT] device_upgrade Platega: неверная сумма {amount}")
            return None

        meta = dict(upgrade_meta)
        meta['cms_name'] = 'platega'
        meta.setdefault('registration_type', 'bot')

        payload = {
            "paymentDetails": {"amount": amount, "currency": "RUB"},
            "description": f"Расширение лимита устройств до {new_limit}",
            "return": return_url,
            "failedUrl": return_url,
            "payload": json.dumps(meta, ensure_ascii=False),
        }

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                "https://app.platega.io/v2/transaction/process",
                headers={
                    "Content-Type": "application/json",
                    "X-MerchantId": str(merchant_id),
                    "X-Secret": str(api_secret),
                },
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        tx_id = data.get('transactionId') or data.get('id')
        redirect_url = data.get('url') or data.get('redirect') or data.get('paymentLink')
        if not tx_id or not redirect_url:
            logger.error(f"[PAYMENT] device_upgrade Platega v2 неполный ответ: {data}")
            return None

        payment_id = f"PLATEGA_{tx_id}"

        await db_helpers.add_payment(
            payment_id=payment_id,
            telegram_id=user_id,
            amount=amount,
            currency="RUB",
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
        logger.info(f"[PAYMENT] device_upgrade Platega v2 создан: {payment_id}, user={user_id}, new_limit={new_limit}")
        return payment_id, redirect_url

    except Exception as e:
        logger.error(f"[PAYMENT] device_upgrade Platega ошибка: {type(e).__name__}: {e}")
        return None


async def create_cryptobot_invoice_device_upgrade(
    token: str,
    user_id: int,
    new_limit: int,
    upgrade_meta: dict,
    return_url: str,
) -> Optional[tuple[str, str, str]]:
    """Создаёт CryptoBot-инвойс для расширения лимита устройств.

    Цена в `upgrade_meta['price']` всегда в рублях — отправляем через
    fiat-инвойс CryptoBot (`currency_type='fiat', fiat='RUB'`), CryptoBot
    сам конвертит в крипту по курсу.

    Возвращает (payment_id, pay_url, payload) или None.
    `payload` нужен вызывающему чтобы запустить автопроверку.
    """
    try:
        amount = float(upgrade_meta.get('price') or 0)
        if amount <= 0:
            logger.error(f"[PAYMENT] device_upgrade CryptoBot: неверная сумма {amount}")
            return None

        # Кодируем metadata в payload, чтобы автопроверка смогла достать
        # device_upgrade-параметры даже если в инвойсе они потерялись.
        meta = dict(upgrade_meta)
        meta.setdefault('registration_type', 'bot')

        # CryptoBot допускает payload до 1024 символов; кодируем JSON.
        payload_str = json.dumps({
            'op': 'device_upgrade',
            'user_id': user_id,
            'new_limit': new_limit,
            'price': amount,
        }, ensure_ascii=False)

        invoice_amount_part = cryptobot_fiat_invoice_body(amount)

        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                'https://pay.crypt.bot/api/createInvoice',
                headers={'Crypto-Pay-API-Token': token},
                json={
                    **invoice_amount_part,
                    'description': f'Расширение лимита устройств до {new_limit}',
                    'payload': payload_str,
                    # CryptoBot принимает только: viewItem, openChannel, openBot, callback.
                    'paid_btn_name': 'openBot',
                    'paid_btn_url': return_url,
                    'allow_comments': False,
                },
            )
            response.raise_for_status()
            data = response.json()

        if not data.get('ok') or not data.get('result'):
            logger.error(f"[PAYMENT] device_upgrade CryptoBot ответ не ok: {data}")
            return None

        invoice = data['result']
        invoice_id = invoice.get('invoice_id')
        pay_url = invoice.get('pay_url') or invoice.get('mini_app_invoice_url')
        if not invoice_id or not pay_url:
            logger.error(f"[PAYMENT] device_upgrade CryptoBot нет invoice_id/pay_url: {invoice}")
            return None

        payment_id = f"CRYPTO_DEVICE_UPGRADE_{invoice_id}"
        meta_for_db = dict(meta)
        meta_for_db['payload'] = payload_str
        meta_for_db.setdefault('payment_method', 'CryptoBot')

        await db_helpers.add_payment(
            payment_id=payment_id,
            telegram_id=user_id,
            amount=amount,
            currency='RUB',
            metadata_json=json.dumps(meta_for_db, ensure_ascii=False),
        )
        logger.info(
            f"[PAYMENT] device_upgrade CryptoBot создан: {payment_id}, "
            f"user={user_id}, new_limit={new_limit}, amount={amount}₽"
        )
        return payment_id, pay_url, payload_str

    except Exception as e:
        logger.error(f"[PAYMENT] device_upgrade CryptoBot ошибка: {type(e).__name__}: {e}")
        return None
