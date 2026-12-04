"""Создание платежей в Platega (v2 endpoint).

Используется и ботом, и сайтом. v2: метод оплаты выбирает плательщик
на странице Platega; ``transactionId`` генерирует Platega.
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import re
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

import db_helpers

from .helpers import build_payment_metadata

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_TME_LOCAL_RE = re.compile(r"[^A-Za-z0-9._+-]")

PLATEGA_API_BASE = "https://app.platega.io"
PLATEGA_V2_PATH = "/v2/transaction/process"
PLATEGA_BALANCE_PATH = "/balance/all"

_last_logged_proxy_hint: Optional[str] = None
_last_logged_api_base: Optional[str] = None


def normalize_platega_api_base(raw: Optional[str]) -> Optional[str]:
    """``https://host[:port][/prefix]`` без завершающего ``/``; мусор — None.

    Без схемы подставляется ``https://``.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "https://" + text
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path.rstrip('/')}"


async def resolve_platega_api_base() -> str:
    """``platega_api_url`` из настроек, иначе ``PLATEGA_API_URL``, иначе app.platega.io."""
    global _last_logged_api_base
    raw = None
    try:
        from app_config import app_conf

        if getattr(app_conf, "_settings_cache", None):
            raw = app_conf.get("platega_api_url")
        else:
            raw = await db_helpers.get_setting_by_key("platega_api_url", "")
    except Exception:
        raw = None

    base = normalize_platega_api_base(raw)
    if not base and str(raw or "").strip():
        logger.warning("Platega API: некорректный platega_api_url, используется адрес по умолчанию")
    base = base or normalize_platega_api_base(os.getenv("PLATEGA_API_URL")) or PLATEGA_API_BASE
    if base != PLATEGA_API_BASE and base != _last_logged_api_base:
        logger.info("Platega API: base=%s", base)
    _last_logged_api_base = base
    return base


def normalize_platega_proxy_url(raw: Optional[str]) -> Optional[str]:
    """Пустая строка — напрямую. socks:// и socks5:// становятся socks5h://.

    У HTTP-прокси имя app.platega.io решает сам прокси. У socks5:// его
    решает сервер бота, и запрос падает, если DNS до Platega отсюда нет.
    socks5h:// отдаёт имя прокси, как HTTP CONNECT.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = text.split("://", 1)
    if len(parts) != 2:
        return text
    scheme = parts[0].lower()
    if scheme in ("socks", "socks5"):
        return "socks5h://" + parts[1]
    if scheme != parts[0]:
        return scheme + "://" + parts[1]
    return text


def _proxy_log_hint(proxy_url: str) -> str:
    try:
        parsed = urlsplit(proxy_url)
        host = parsed.hostname or "?"
        if parsed.port:
            return f"{parsed.scheme}://{host}:{parsed.port}"
        return f"{parsed.scheme}://{host}"
    except Exception:
        return "proxy"


def _maybe_log_proxy(proxy: str) -> None:
    global _last_logged_proxy_hint
    hint = _proxy_log_hint(proxy)
    if hint == _last_logged_proxy_hint:
        return
    _last_logged_proxy_hint = hint
    logger.info("Platega API: proxy=%s", hint)


async def resolve_platega_proxy_url() -> Optional[str]:
    """``platega_proxy_url`` из настроек, иначе ``PLATEGA_PROXY_URL``."""
    cache_loaded = False
    raw = None
    try:
        from app_config import app_conf

        cache_loaded = bool(getattr(app_conf, "_settings_cache", None))
        if cache_loaded:
            raw = app_conf.get("platega_proxy_url")
    except Exception:
        raw = None

    if not cache_loaded:
        try:
            raw = await db_helpers.get_setting_by_key("platega_proxy_url", "")
        except Exception:
            raw = None

    proxy = normalize_platega_proxy_url(raw)
    if proxy:
        _maybe_log_proxy(proxy)
        return proxy

    env_proxy = normalize_platega_proxy_url(os.getenv("PLATEGA_PROXY_URL"))
    if env_proxy:
        _maybe_log_proxy(env_proxy)
        return env_proxy
    return None


def platega_client_kwargs(timeout: float, proxy: Optional[str]) -> dict:
    """Аргументы httpx.AsyncClient. Пустой прокси — прямое подключение."""
    kwargs: dict = {"timeout": timeout, "trust_env": False}
    if not proxy:
        return kwargs
    params = inspect.signature(httpx.AsyncClient.__init__).parameters
    if "proxy" in params:
        kwargs["proxy"] = proxy
    else:
        kwargs["proxies"] = proxy
    return kwargs


class PlategaHttpError(Exception):
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text
        super().__init__(f"HTTP {status_code}: {(text or '')[:200]}")


def _socks_without_socksio(proxy: Optional[str]) -> bool:
    if not proxy:
        return False
    scheme = (urlsplit(proxy).scheme or "").lower()
    if not scheme.startswith("socks"):
        return False
    return importlib.util.find_spec("socksio") is None


def _platega_requests(
    method: str,
    url: str,
    timeout: float,
    headers: dict,
    json_body: Optional[dict],
    proxy: str,
) -> Any:
    """SOCKS через requests + PySocks. httpx для SOCKS требует пакет socksio."""
    import requests

    resp = requests.request(
        method,
        url,
        headers=headers,
        json=json_body,
        timeout=timeout,
        proxies={"http": proxy, "https": proxy},
    )
    if resp.status_code >= 400:
        raise PlategaHttpError(resp.status_code, resp.text or "")
    return resp.json()


async def platega_request(
    method: str,
    url: str,
    *,
    timeout: float,
    headers: dict,
    json_body: Optional[dict] = None,
) -> Any:
    """``url`` — путь API (``/v2/...``) от адреса из настроек или полный URL."""
    if url.startswith("/"):
        url = await resolve_platega_api_base() + url
    proxy = await resolve_platega_proxy_url()
    if _socks_without_socksio(proxy):
        return await asyncio.to_thread(
            _platega_requests, method, url, timeout, headers, json_body, proxy or "",
        )
    async with httpx.AsyncClient(**platega_client_kwargs(timeout, proxy)) as client:
        resp = await client.request(method, url, headers=headers, json=json_body)
        if resp.status_code >= 400:
            raise PlategaHttpError(resp.status_code, resp.text or "")
        return resp.json()


def _clean_user_email(value: str) -> str:
    raw = (value or "").strip()
    if _EMAIL_RE.fullmatch(raw):
        return raw
    return ""


def _tme_address(local: str) -> str:
    """Постоянный идентификатор в виде redacted@example.invalid, как просит Platega без почты."""
    raw = _TME_LOCAL_RE.sub("", (local or "").strip().lstrip("@"))
    if not raw:
        return ""
    return f"{raw[:64]}@t.me"


async def platega_payer_metadata(telegram_id: int, email: str = "") -> dict:
    """Platega: userId, userName и user_email в metadata транзакции.

    userId — Telegram ID. userName — real_username из users, иначе ``none``.
    user_email — привязанная почта, иначе redacted@example.invalid,
    а если имени Remnawave нет — redacted@example.invalid.
    """
    name = "none"
    linked = _clean_user_email(email)
    remnawave_name = ""
    try:
        user = await db_helpers.get_user(int(telegram_id))
    except Exception:
        user = None
    if user:
        raw = (user.get("real_username") or "").strip().lstrip("@")
        if raw:
            name = raw
        remnawave_name = (user.get("remnawave_username") or "").strip()
        if not linked:
            linked = _clean_user_email(user.get("email") or "")
    if linked:
        user_email = linked
        email_source = "linked"
    else:
        user_email = _tme_address(remnawave_name)
        email_source = "remnawave"
        if not user_email:
            user_email = _tme_address(str(telegram_id))
            email_source = "id"
    logger.info(
        f"[PAYMENT] Platega payer metadata userId={telegram_id} "
        f"userName={name} user_email={email_source}"
    )
    return {
        "userId": str(telegram_id),
        "userName": name,
        "user_email": user_email,
    }


async def build_platega_v2_body(
    *,
    amount: float,
    currency: str,
    description: str,
    return_url: str,
    failed_url: str,
    payload_meta: dict,
    user_id: int,
    email: str = "",
) -> dict:
    payer = await platega_payer_metadata(user_id, email=email)
    payload_meta["userId"] = payer["userId"]
    payload_meta["userName"] = payer["userName"]
    return {
        "paymentDetails": {"amount": amount, "currency": currency},
        "description": description,
        "return": return_url,
        "failedUrl": failed_url,
        "payload": json.dumps(payload_meta, ensure_ascii=False),
        "metadata": payer,
    }


async def create_platega_payment_shared(
    merchant_id: str,
    api_secret: str,
    amount: float,
    tariff: dict,
    user_id: int,
    return_url: str,
    registration_type: str = "telegram",
    email: str = "",
    payment_method_id: int = 2,  # deprecated: в v2 endpoint метод выбирает плательщик
    **extra,
) -> Optional[tuple[str, str]]:
    """Создаёт платёж Platega через v2 endpoint /v2/transaction/process.

    Метод оплаты выбирается плательщиком на странице Platega.
    Возвращает (payment_id, redirect_url) или None при ошибке.
    """
    _ = payment_method_id  # больше не используется в v2
    try:
        tariff_id = tariff["id"]
        days = int(tariff["days"])

        meta = build_payment_metadata(
            user_id=user_id,
            tariff_id=tariff_id,
            days=days,
            price=amount,
            limit_ip=int(tariff.get("limit_ip") or 0),
            registration_type=registration_type,
            email=email,
            cms_name="platega",
            **extra,
        )

        payload = await build_platega_v2_body(
            amount=amount,
            currency="RUB",
            description=f"Подписка: {tariff['name']}",
            return_url=return_url,
            failed_url=return_url,
            payload_meta=meta,
            user_id=user_id,
            email=email,
        )

        data = await platega_request(
            "POST",
            PLATEGA_V2_PATH,
            timeout=15,
            headers={
                "Content-Type": "application/json",
                "X-MerchantId": str(merchant_id),
                "X-Secret": str(api_secret),
            },
            json_body=payload,
        )

        # В v2 transactionId генерирует Platega — сохраняем его как payment_id
        tx_id = data.get("transactionId") or data.get("id")
        redirect_url = (
            data.get("url") or data.get("redirect") or data.get("paymentLink")
        )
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
        logger.info(
            f"[PAYMENT] Platega v2 платёж создан: {payment_id}, "
            f"user={user_id}, type={registration_type}"
        )
        return payment_id, redirect_url

    except Exception as e:
        logger.error(f"[PAYMENT] Platega v2 ошибка: {type(e).__name__}: {e}")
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
    """Создаёт платёж Platega через v2 endpoint для расширения лимита устройств.

    upgrade_meta — результат device_upgrade_service.build_payment_metadata().
    Возвращает (payment_id, redirect_url) или None.
    """
    _ = payment_method_id  # больше не используется в v2
    try:
        amount = float(upgrade_meta.get("price") or 0)
        if amount <= 0:
            logger.error(f"[PAYMENT] device_upgrade Platega: неверная сумма {amount}")
            return None

        meta = dict(upgrade_meta)
        meta["cms_name"] = "platega"
        meta.setdefault("registration_type", "bot")

        payload = await build_platega_v2_body(
            amount=amount,
            currency="RUB",
            description=f"Расширение лимита устройств до {new_limit}",
            return_url=return_url,
            failed_url=return_url,
            payload_meta=meta,
            user_id=user_id,
        )

        data = await platega_request(
            "POST",
            PLATEGA_V2_PATH,
            timeout=15,
            headers={
                "Content-Type": "application/json",
                "X-MerchantId": str(merchant_id),
                "X-Secret": str(api_secret),
            },
            json_body=payload,
        )

        tx_id = data.get("transactionId") or data.get("id")
        redirect_url = (
            data.get("url") or data.get("redirect") or data.get("paymentLink")
        )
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
        logger.info(
            f"[PAYMENT] device_upgrade Platega v2 создан: {payment_id}, "
            f"user={user_id}, new_limit={new_limit}"
        )
        return payment_id, redirect_url

    except Exception as e:
        logger.error(
            f"[PAYMENT] device_upgrade Platega ошибка: {type(e).__name__}: {e}"
        )
        return None


async def fetch_platega_balances(
    merchant_id: str,
    api_secret: str,
) -> tuple[list[dict], str | None]:
    """GET /balance/all — список балансов мерчанта.

    Возвращает (balances, error_message). При успехе error_message = None.
    """
    mid = (merchant_id or "").strip()
    secret = (api_secret or "").strip()
    if not mid or not secret:
        return [], "Platega: не заданы MerchantId или Secret"

    try:
        data = await platega_request(
            "GET",
            PLATEGA_BALANCE_PATH,
            timeout=12,
            headers={
                "X-MerchantId": mid,
                "X-Secret": secret,
            },
        )
    except PlategaHttpError as e:
        logger.warning(
            f"[PAYMENT] Platega balance HTTP {e.status_code}: {(e.text or '')[:200]}"
        )
        return [], f"Platega API: HTTP {e.status_code}"
    except Exception as e:
        logger.warning(f"[PAYMENT] Platega balance error: {type(e).__name__}: {e}")
        return [], "Не удалось получить баланс Platega"

    if not isinstance(data, list):
        return [], "Некорректный ответ Platega API"

    balances: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        currency = str(item.get("currency") or "").strip().upper()
        if not currency:
            continue
        try:
            amount = float(item.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        row: dict = {"currency": currency, "amount": amount}
        frozen = item.get("frozenBalance")
        if frozen is not None:
            try:
                row["frozenBalance"] = float(frozen)
            except (TypeError, ValueError):
                pass
        balances.append(row)

    return balances, None


__all__ = [
    "PLATEGA_API_BASE",
    "PLATEGA_V2_PATH",
    "PLATEGA_BALANCE_PATH",
    "normalize_platega_api_base",
    "resolve_platega_api_base",
    "platega_payer_metadata",
    "build_platega_v2_body",
    "create_platega_payment_shared",
    "create_platega_payment_device_upgrade",
    "fetch_platega_balances",
    "resolve_platega_proxy_url",
    "platega_client_kwargs",
    "platega_request",
]
