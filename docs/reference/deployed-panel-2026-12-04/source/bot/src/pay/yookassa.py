"""Создание платежей в YooKassa.

Используется и ботом, и сайтом. Конкретная конфигурация (shop_id,
secret_key) передаётся параметрами — не подтягивается из app_conf,
чтобы один и тот же модуль работал из разных мест с разными
учётками (бот, сайт).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import uuid as _uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Sequence
from urllib.parse import urlsplit

# Внешний SDK ЮKassa. В Python 3 absolute imports — пакет `yookassa` будет
# найден в site-packages, не в текущем каталоге `src/pay/`.
from yookassa import Configuration, Payment
from yookassa.client import ApiClient
from yookassa.domain.request.payment_request_builder import PaymentRequestBuilder

import db_helpers

from .helpers import build_payment_metadata

logger = logging.getLogger(__name__)

_yookassa_patch_lock = threading.Lock()
_yookassa_tls = threading.local()
_orig_request = None
_orig_init = None
_yookassa_session_patched = False
_last_logged_proxy_hint: Optional[str] = None


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, '') or default)
    except ValueError:
        return default


# SDK вызывает requests без timeout: без явного значения запрос может висеть часами.
HTTP_CONNECT_TIMEOUT = _env_float('YOOKASSA_CONNECT_TIMEOUT', 5.0)
HTTP_READ_TIMEOUT = _env_float('YOOKASSA_READ_TIMEOUT', 10.0)

# Отдельный пул: зависшая ЮKassa не должна занимать общий executor event loop.
_yookassa_executor = ThreadPoolExecutor(
    max_workers=max(2, int(_env_float('YOOKASSA_MAX_WORKERS', 6))),
    thread_name_prefix='yookassa',
)


def _http_timeout(timeout: float) -> tuple[float, float]:
    read = max(1.0, min(HTTP_READ_TIMEOUT, timeout))
    return (min(HTTP_CONNECT_TIMEOUT, read), read)


async def _run_api(timeout: float, fn, *args):
    """Вызов SDK в пуле ЮKassa; HTTP-таймаут срабатывает раньше asyncio-страховки."""
    loop = asyncio.get_running_loop()
    return await asyncio.wait_for(
        loop.run_in_executor(_yookassa_executor, fn, *args, _http_timeout(timeout)),
        timeout=timeout + HTTP_CONNECT_TIMEOUT + 2,
    )


def normalize_yookassa_proxy_url(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    return s or None


def _proxy_log_hint(proxy_url: str) -> str:
    try:
        u = urlsplit(proxy_url)
        host = u.hostname or "?"
        if u.port:
            return f"{u.scheme}://{host}:{u.port}"
        return f"{u.scheme}://{host}"
    except Exception:
        return "proxy"


def _maybe_log_proxy(proxy: str) -> None:
    global _last_logged_proxy_hint
    hint = _proxy_log_hint(proxy)
    if hint == _last_logged_proxy_hint:
        return
    _last_logged_proxy_hint = hint
    logger.info("YooKassa API: proxy=%s", hint)


async def resolve_yookassa_proxy_url() -> Optional[str]:
    """``yookassa_proxy_url`` из настроек, иначе ``YOOKASSA_PROXY_URL``."""
    cache_loaded = False
    raw = None
    try:
        from app_config import app_conf

        cache_loaded = bool(getattr(app_conf, "_settings_cache", None))
        if cache_loaded:
            raw = app_conf.get("yookassa_proxy_url")
    except Exception:
        raw = None

    if not cache_loaded:
        try:
            raw = await db_helpers.get_setting_by_key("yookassa_proxy_url", "")
        except Exception:
            raw = None

    proxy = normalize_yookassa_proxy_url(raw)
    if proxy:
        _maybe_log_proxy(proxy)
        return proxy

    env_proxy = normalize_yookassa_proxy_url(os.getenv("YOOKASSA_PROXY_URL"))
    if env_proxy:
        _maybe_log_proxy(env_proxy)
        return env_proxy
    return None


def _ensure_yookassa_session_proxy_patch() -> None:
    """Патч SDK: ключи, прокси и HTTP-таймаут из thread-local вызова.

    У официального клиента нет ``proxy=``/``timeout=``, а ключи он берёт из
    глобального ``Configuration`` — с thread-local вызовы бота и сайта
    идут параллельно без общей блокировки.
    """
    global _yookassa_session_patched
    if _yookassa_session_patched:
        return
    with _yookassa_patch_lock:
        if _yookassa_session_patched:
            return
        _patch_api_client()
        _yookassa_session_patched = True


def _patch_api_client() -> None:
    global _orig_request, _orig_init
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3 import Retry

    _orig_init = ApiClient.__init__
    _orig_request = ApiClient.request

    def __init__(self):
        _orig_init(self)
        creds = getattr(_yookassa_tls, "creds", None)
        if creds:
            self.shop_id, self.shop_password = creds
            self.auth_token = None

    def get_session(self):
        session = requests.Session()
        # Повтор только для 202 на POST (как в SDK); обрыв/таймаут сети — без повторов.
        retries = Retry(
            total=1, connect=0, read=0, other=0, status=1,
            backoff_factor=self.timeout / 1000,
            allowed_methods=['POST'],
            status_forcelist=[202],
        )
        session.mount('https://', HTTPAdapter(max_retries=retries))
        proxy = getattr(_yookassa_tls, "proxy", None)
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        http_timeout = getattr(_yookassa_tls, "timeout", None) or _http_timeout(HTTP_READ_TIMEOUT)
        orig_session_request = session.request

        def request_with_timeout(method, url, **kwargs):
            kwargs.setdefault('timeout', http_timeout)
            return orig_session_request(method, url, **kwargs)

        session.request = request_with_timeout
        return session

    def request(self, method="", path="", query_params=None, headers=None, body=None):
        try:
            return _orig_request(self, method, path, query_params, headers, body)
        except AttributeError as exc:
            # SDK на обрыве прокси делает e.response.status_code, а response is None.
            cause = exc.__context__
            if (
                cause is not None
                and getattr(cause, "response", None) is None
                and "status_code" in str(exc)
            ):
                raise cause from None
            raise

    ApiClient.__init__ = __init__
    ApiClient.get_session = get_session
    ApiClient.request = request


def _call_sdk(shop_id: str, secret_key: str, proxy_url: Optional[str], http_timeout, fn, *args):
    """Вызов SDK с ключами/прокси/таймаутом текущего потока."""
    _ensure_yookassa_session_proxy_patch()
    # Configuration.instantiate() требует непустые глобальные ключи; реальные — из thread-local.
    if not Configuration.account_id or not Configuration.secret_key:
        Configuration.account_id = shop_id
        Configuration.secret_key = secret_key
    _yookassa_tls.creds = (shop_id, secret_key)
    _yookassa_tls.proxy = proxy_url
    _yookassa_tls.timeout = http_timeout
    try:
        return fn(*args)
    finally:
        _yookassa_tls.creds = None
        _yookassa_tls.proxy = None
        _yookassa_tls.timeout = None


def get_site_yookassa_credentials_from_env() -> tuple[str, str]:
    """Ключи отдельного магазина сайта (WEBSITE_YOOKASSA_* в .env бота)."""
    return (
        os.getenv('WEBSITE_YOOKASSA_SHOP_ID', '').strip(),
        os.getenv('WEBSITE_YOOKASSA_SECRET_KEY', '').strip(),
    )


def iter_yookassa_credentials(
    *,
    bot_shop_id: str,
    bot_secret_key: str,
    site_shop_id: str = '',
    site_secret_key: str = '',
    registration_type: str | None = None,
    preferred_shop_id: str | None = None,
) -> list[tuple[str, str]]:
    """Уникальные пары shop_id/secret_key в порядке приоритета для webhook/API.

    • registration_type ``site`` — сначала WEBSITE_YOOKASSA_*, затем ключи бота.
    • иначе — сначала ключи бота, затем сайта (если заданы отдельно).
    • preferred_shop_id (из metadata) — поднимает нужный магазин на первое место.
    """
    bot = ((bot_shop_id or '').strip(), (bot_secret_key or '').strip())
    site = ((site_shop_id or '').strip(), (site_secret_key or '').strip())

    def _valid(pair: tuple[str, str]) -> bool:
        return bool(pair[0] and pair[1])

    reg = (registration_type or '').strip().lower()
    if reg == 'site':
        preferred_order = [site, bot]
    else:
        preferred_order = [bot, site]

    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    pref_shop = (preferred_shop_id or '').strip()
    if pref_shop:
        for pair in (bot, site):
            if _valid(pair) and pair[0] == pref_shop and pair not in seen:
                pairs.append(pair)
                seen.add(pair)

    for pair in preferred_order:
        if _valid(pair) and pair not in seen:
            pairs.append(pair)
            seen.add(pair)

    for pair in (bot, site):
        if _valid(pair) and pair not in seen:
            pairs.append(pair)
            seen.add(pair)

    return pairs


def _find_one_refund_sync(
    refund_id: str,
    shop_id: str,
    secret_key: str,
    proxy_url: Optional[str],
    http_timeout,
):
    """Синхронный Refund.find_one с credentials в том же потоке."""
    from yookassa import Refund

    return _call_sdk(shop_id, secret_key, proxy_url, http_timeout, Refund.find_one, refund_id)


def _find_one_payment_sync(
    payment_id: str,
    shop_id: str,
    secret_key: str,
    proxy_url: Optional[str],
    http_timeout,
):
    """Синхронный find_one с credentials в том же потоке."""
    return _call_sdk(shop_id, secret_key, proxy_url, http_timeout, Payment.find_one, payment_id)


def _create_payment_sync(
    shop_id: str,
    secret_key: str,
    payment_request,
    idempotence_key: str,
    proxy_url: Optional[str],
    http_timeout,
):
    """Синхронный Payment.create с credentials в том же потоке."""
    return _call_sdk(
        shop_id, secret_key, proxy_url, http_timeout,
        Payment.create, payment_request, idempotence_key,
    )


async def create_yookassa_payment_api(
    shop_id: str,
    secret_key: str,
    payment_request,
    idempotence_key: str,
    *,
    timeout: float = 10.0,
):
    """Создаёт платёж через API ЮKassa с явными credentials (без глобального Configuration)."""
    if not shop_id or not secret_key:
        return None
    try:
        proxy = await resolve_yookassa_proxy_url()
        return await _run_api(
            timeout, _create_payment_sync,
            shop_id, secret_key, payment_request, idempotence_key, proxy,
        )
    except asyncio.TimeoutError:
        logger.error(f"[YooKassa] API timeout create shop={shop_id}")
        return None
    except Exception as exc:
        logger.error(f"[YooKassa] create shop={shop_id}: {type(exc).__name__}: {exc}")
        return None


async def find_yookassa_payment(
    payment_id: str,
    *,
    metadata: dict | None = None,
    bot_shop_id: str,
    bot_secret_key: str,
    site_shop_id: str = '',
    site_secret_key: str = '',
    timeout: float = 10.0,
):
    """Ищет платёж в API, перебирая ключи бота/сайта по metadata."""
    meta = metadata or {}
    pairs = iter_yookassa_credentials(
        bot_shop_id=bot_shop_id,
        bot_secret_key=bot_secret_key,
        site_shop_id=site_shop_id,
        site_secret_key=site_secret_key,
        registration_type=meta.get('registration_type'),
        preferred_shop_id=meta.get('yookassa_shop_id'),
    )
    proxy = await resolve_yookassa_proxy_url()
    for shop_id, secret in pairs:
        try:
            payment = await _run_api(
                timeout, _find_one_payment_sync, payment_id, shop_id, secret, proxy,
            )
            if payment is not None:
                return payment
        except asyncio.TimeoutError:
            logger.error(f"[YooKassa] API timeout find_one {payment_id} shop={shop_id}")
        except Exception as exc:
            logger.warning(
                f"[YooKassa] find_one {payment_id} shop={shop_id}: {type(exc).__name__}: {exc}"
            )
    return None


async def fetch_yookassa_payment_status(
    payment_id: str,
    shop_id: str,
    secret_key: str,
    *,
    timeout: float = 10.0,
) -> str | None:
    """Статус платежа через API ЮKassa или None (не найден / ошибка / другой shop)."""
    if not payment_id or not shop_id or not secret_key:
        return None
    try:
        proxy = await resolve_yookassa_proxy_url()
        payment = await _run_api(
            timeout, _find_one_payment_sync, payment_id, shop_id, secret_key, proxy,
        )
        if payment is None:
            return None
        status = getattr(payment, 'status', None)
        return str(status).lower() if status else None
    except asyncio.TimeoutError:
        logger.error(f"[YooKassa] API timeout find_one {payment_id} shop={shop_id}")
        return None
    except Exception as exc:
        logger.warning(
            f"[YooKassa] find_one {payment_id} shop={shop_id}: {type(exc).__name__}: {exc}"
        )
        return None


async def verify_yookassa_refund_webhook(
    refund_id: str,
    payment_id: str,
    *,
    metadata: dict | None,
    bot_shop_id: str,
    bot_secret_key: str,
    site_shop_id: str = '',
    site_secret_key: str = '',
    timeout: float = 10.0,
) -> bool:
    """Подтверждает refund.succeeded: в API возврат succeeded и ссылается на этот платёж."""
    if not refund_id or not payment_id:
        return False
    meta = metadata or {}
    pairs = iter_yookassa_credentials(
        bot_shop_id=bot_shop_id,
        bot_secret_key=bot_secret_key,
        site_shop_id=site_shop_id,
        site_secret_key=site_secret_key,
        registration_type=meta.get('registration_type'),
        preferred_shop_id=meta.get('yookassa_shop_id'),
    )
    if not pairs:
        logger.warning(f"[YooKassa] refund verify {refund_id}: нет shop_id/secret")
        return False
    proxy = await resolve_yookassa_proxy_url()
    for shop_id, secret in pairs:
        try:
            refund = await _run_api(
                timeout, _find_one_refund_sync, refund_id, shop_id, secret, proxy,
            )
        except asyncio.TimeoutError:
            logger.error(f"[YooKassa] API timeout refund {refund_id} shop={shop_id}")
            continue
        except Exception as exc:
            logger.warning(
                f"[YooKassa] refund {refund_id} shop={shop_id}: {type(exc).__name__}: {exc}"
            )
            continue
        if refund is None:
            continue
        status = str(getattr(refund, 'status', '') or '').lower()
        linked = str(getattr(refund, 'payment_id', '') or '')
        if status == 'succeeded' and linked == payment_id:
            logger.info(
                f"[YooKassa] refund verify OK: refund={refund_id} payment={payment_id} shop={shop_id}"
            )
            return True
    logger.warning(
        f"[YooKassa] refund verify FAILED: refund={refund_id} payment={payment_id}"
    )
    return False


async def verify_yookassa_payment_webhook(
    payment_id: str,
    *,
    expected_statuses: Sequence[str],
    metadata: dict | None,
    bot_shop_id: str,
    bot_secret_key: str,
    site_shop_id: str = '',
    site_secret_key: str = '',
    timeout: float = 10.0,
    webhook_recipient_account_id: str | None = None,
) -> bool:
    """Подтверждает webhook через API ЮKassa (официальный способ проверки).

    Перебирает ключи бота и/или сайта — у магазинов могут быть разные shop_id/secret.
    """
    expected = {str(s).strip().lower() for s in expected_statuses if s}
    if not expected:
        return False

    meta = metadata or {}
    preferred_shop = (
        meta.get('yookassa_shop_id')
        or webhook_recipient_account_id
    )
    pairs = iter_yookassa_credentials(
        bot_shop_id=bot_shop_id,
        bot_secret_key=bot_secret_key,
        site_shop_id=site_shop_id,
        site_secret_key=site_secret_key,
        registration_type=meta.get('registration_type'),
        preferred_shop_id=preferred_shop,
    )
    if not pairs:
        logger.warning(f"[YooKassa] API verify {payment_id}: нет настроенных shop_id/secret")
        return False

    last_status: str | None = None
    last_error_shop: str | None = None
    for shop_id, secret in pairs:
        status = await fetch_yookassa_payment_status(
            payment_id, shop_id, secret, timeout=timeout,
        )
        if status in expected:
            logger.info(
                f"[YooKassa] API verify OK: payment={payment_id} status={status} "
                f"shop={shop_id} reg={meta.get('registration_type', '—')}"
            )
            return True
        if status is not None:
            last_status = status
            last_error_shop = shop_id

    logger.warning(
        f"[YooKassa] API verify FAILED: payment={payment_id}, "
        f"tried_shops={[p[0] for p in pairs]}, expected={sorted(expected)}, "
        f"last_api_status={last_status!r} (shop={last_error_shop})"
    )
    return False


async def create_yookassa_payment_shared(
    shop_id: str,
    secret_key: str,
    amount: float,
    currency: str,
    tariff: dict,
    user_id: int,
    return_url: str,
    registration_type: str = "telegram",
    email: str = "",
    sbp_only: bool = False,
    **extra,
) -> Optional[tuple[str, str]]:
    """Создаёт платёж YooKassa, сохраняет в БД.

    Возвращает (payment_id, confirmation_url) или None при ошибке.
    """
    try:
        tariff_id = tariff["id"]
        days = int(tariff["days"])
        price_str = f"{amount:.2f}"
        idempotence = str(_uuid.uuid4())

        receipt_email = email if (
            email and "@" in email and not email.startswith("tg:")
        ) else f"tg{user_id}@gmail.com"

        meta = build_payment_metadata(
            user_id=user_id,
            tariff_id=tariff_id,
            days=days,
            price=amount,
            limit_ip=int(tariff.get("limit_ip") or 0),
            registration_type=registration_type,
            email=email,
            bot_payment_uuid=idempotence,
            **extra,
        )
        meta["yookassa_shop_id"] = shop_id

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

        response = await create_yookassa_payment_api(
            shop_id,
            secret_key,
            builder.build(),
            idempotence,
            timeout=10.0,
        )

        if not (response and response.confirmation and response.confirmation.confirmation_url):
            logger.error("[PAYMENT] YooKassa не вернула confirmation_url")
            return None

        await db_helpers.add_payment(
            payment_id=response.id,
            telegram_id=user_id,
            amount=amount,
            currency=currency,
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
        logger.info(
            f"[PAYMENT] YooKassa платёж создан: {response.id}, "
            f"user={user_id}, type={registration_type}"
        )
        return response.id, response.confirmation.confirmation_url

    except Exception as e:
        logger.error(f"[PAYMENT] YooKassa ошибка: {type(e).__name__}: {e}")
        return None


async def create_yookassa_payment_device_upgrade(
    shop_id: str,
    secret_key: str,
    user_id: int,
    new_limit: int,
    upgrade_meta: dict,
    return_url: str,
    email: str = "",
) -> Optional[tuple[str, str]]:
    """Создаёт платёж YooKassa для расширения лимита устройств.

    upgrade_meta — результат device_upgrade_service.build_payment_metadata().
    Возвращает (payment_id, confirmation_url) или None.
    """
    try:
        amount = float(upgrade_meta.get("price") or 0)
        if amount <= 0:
            logger.error(f"[PAYMENT] device_upgrade YooKassa: неверная сумма {amount}")
            return None

        currency = upgrade_meta.get("currency", "RUB")
        price_str = f"{amount:.2f}"
        idempotence = str(_uuid.uuid4())

        receipt_email = email if (
            email and "@" in email and not email.startswith("tg:")
        ) else f"tg{user_id}@gmail.com"
        description = f"Расширение лимита устройств до {new_limit}"

        # Метаданные = upgrade_meta + bot_payment_uuid
        meta = dict(upgrade_meta)
        meta["bot_payment_uuid"] = idempotence
        meta.setdefault("registration_type", "bot")
        meta["yookassa_shop_id"] = shop_id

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

        response = await create_yookassa_payment_api(
            shop_id,
            secret_key,
            builder.build(),
            idempotence,
            timeout=10.0,
        )

        if not (response and response.confirmation and response.confirmation.confirmation_url):
            logger.error(
                "[PAYMENT] device_upgrade YooKassa не вернула confirmation_url"
            )
            return None

        await db_helpers.add_payment(
            payment_id=response.id,
            telegram_id=user_id,
            amount=amount,
            currency=currency,
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
        logger.info(
            f"[PAYMENT] device_upgrade YooKassa создан: {response.id}, "
            f"user={user_id}, new_limit={new_limit}"
        )
        return response.id, response.confirmation.confirmation_url

    except Exception as e:
        logger.error(
            f"[PAYMENT] device_upgrade YooKassa ошибка: {type(e).__name__}: {e}"
        )
        return None


__all__ = [
    "create_yookassa_payment_shared",
    "create_yookassa_payment_device_upgrade",
    "create_yookassa_payment_api",
    "find_yookassa_payment",
    "fetch_yookassa_payment_status",
    "get_site_yookassa_credentials_from_env",
    "iter_yookassa_credentials",
    "verify_yookassa_payment_webhook",
]
