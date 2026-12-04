"""Счета Paydex: страница оплаты, подпись вебхука, сверка статуса.

Документация: https://paydex.pro/docs
Валюта только RUB. Сумма — строка с двумя знаками. orderId идемпотентен.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from typing import Optional

import httpx

import db_helpers

from .helpers import build_payment_metadata

logger = logging.getLogger(__name__)

PAYDEX_API_BASE = "https://paydex.pro/api/v1"
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_WEBHOOK_MAX_AGE_SEC = 300


def format_paydex_amount(amount: float) -> str:
    return f"{float(amount):.2f}"


def new_paydex_payment_id() -> str:
    return f"PAYDEX_{uuid.uuid4()}"


def paydex_webhook_fresh(timestamp_header: str, *, now: float | None = None) -> bool:
    """X-Paydex-Timestamp принимается в окне 5 минут."""
    raw = (timestamp_header or "").strip()
    if not raw:
        return False
    try:
        sent = int(raw)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    return abs(current - sent) <= _WEBHOOK_MAX_AGE_SEC


def verify_paydex_webhook_signature(raw_body: bytes, signature_header: str, webhook_secret: str) -> bool:
    """HMAC-SHA256 сырого тела. Заголовок: sha256=<hex>, ключ — webhook_secret."""
    secret = (webhook_secret or "").strip()
    header = (signature_header or "").strip()
    if not secret or not header or raw_body is None:
        return False
    if header.lower().startswith("sha256="):
        got = header.split("=", 1)[1].strip().lower()
    else:
        got = header.lower()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if len(got) != len(expected):
        return False
    return hmac.compare_digest(got, expected)


def _clean_email(value: str) -> str:
    raw = (value or "").strip()
    if _EMAIL_RE.fullmatch(raw):
        return raw
    return ""


async def fetch_paydex_invoice(secret_key: str, invoice_id: str) -> Optional[dict]:
    """GET /invoices/{id}. None, если счёт не подтверждён API."""
    invoice_id = (invoice_id or "").strip()
    secret = (secret_key or "").strip()
    if not invoice_id or not secret:
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{PAYDEX_API_BASE}/invoices/{invoice_id}",
                headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
            )
        if resp.status_code != 200:
            logger.warning(f"[PAYMENT] Paydex GET invoice {invoice_id}: HTTP {resp.status_code}")
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning(f"[PAYMENT] Paydex GET invoice {invoice_id}: {type(e).__name__}: {e}")
        return None


async def create_paydex_payment(
    secret_key: str,
    *,
    amount: float,
    user_id: int,
    description: str,
    return_url: str,
    metadata: dict,
    payment_id: str | None = None,
    email: str = "",
) -> Optional[tuple[str, str]]:
    """POST /invoices. Возвращает (payment_id, url) или None.

    payment_id становится orderId и ключом строки в payments.
    """
    secret = (secret_key or "").strip()
    if not secret or amount <= 0 or not return_url:
        return None
    pid = (payment_id or "").strip() or new_paydex_payment_id()
    customer: dict = {"userId": str(user_id)}
    clean_email = _clean_email(email)
    if clean_email:
        customer["email"] = clean_email
    body = {
        "amount": format_paydex_amount(amount),
        "orderId": pid,
        "description": (description or "Оплата")[:255],
        "successUrl": return_url,
        "failUrl": return_url,
        "customer": customer,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{PAYDEX_API_BASE}/invoices",
                headers={
                    "Authorization": f"Bearer {secret}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json=body,
            )
        if resp.status_code not in (200, 201):
            logger.error(f"[PAYMENT] Paydex счёт {pid}: HTTP {resp.status_code} {resp.text[:300]}")
            return None
        data = resp.json()
    except Exception as e:
        logger.error(f"[PAYMENT] Paydex счёт {pid}: {type(e).__name__}: {e}")
        return None

    url = (data.get("url") or "").strip() if isinstance(data, dict) else ""
    invoice_id = (data.get("id") or "").strip() if isinstance(data, dict) else ""
    if not url or not invoice_id:
        logger.error(f"[PAYMENT] Paydex неполный ответ для {pid}")
        return None

    meta = dict(metadata)
    meta["cms_name"] = "paydex"
    meta["paydex_invoice_id"] = invoice_id
    try:
        await db_helpers.add_payment(
            payment_id=pid,
            telegram_id=user_id,
            amount=float(amount),
            currency="RUB",
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )
    except Exception as e:
        logger.error(f"[PAYMENT] Paydex не сохранён {pid}: {e}")
        return None
    logger.info(f"[PAYMENT] Paydex счёт создан: {pid}, invoice={invoice_id}, user={user_id}")
    return pid, url


async def create_paydex_payment_shared(
    secret_key: str,
    amount: float,
    tariff: dict,
    user_id: int,
    return_url: str,
    registration_type: str = "telegram",
    email: str = "",
    payment_id: str | None = None,
    **extra,
) -> Optional[tuple[str, str]]:
    # Бот передаёт limit_ip отдельно. Нельзя оставлять его в extra:
    # build_payment_metadata получит аргумент дважды и упадёт с TypeError.
    passed_limit = extra.pop("limit_ip", None)
    if passed_limit is None:
        limit_ip = int(tariff.get("limit_ip") or 0)
    else:
        try:
            limit_ip = int(passed_limit)
        except (TypeError, ValueError):
            limit_ip = int(tariff.get("limit_ip") or 0)
    meta = build_payment_metadata(
        user_id=user_id,
        tariff_id=tariff["id"],
        days=int(tariff.get("days") or 0),
        price=amount,
        limit_ip=limit_ip,
        registration_type=registration_type,
        email=email,
        cms_name="paydex",
        **extra,
    )
    return await create_paydex_payment(
        secret_key,
        amount=amount,
        user_id=user_id,
        description=f"Подписка: {tariff.get('name') or ''}".strip(),
        return_url=return_url,
        metadata=meta,
        payment_id=payment_id,
        email=email,
    )


async def create_paydex_payment_device_upgrade(
    secret_key: str,
    user_id: int,
    new_limit: int,
    upgrade_meta: dict,
    return_url: str,
    email: str = "",
) -> Optional[tuple[str, str]]:
    amount = float(upgrade_meta.get("price") or 0)
    if amount <= 0:
        return None
    meta = dict(upgrade_meta)
    meta["cms_name"] = "paydex"
    meta.setdefault("registration_type", "bot")
    return await create_paydex_payment(
        secret_key,
        amount=amount,
        user_id=user_id,
        description=f"Расширение лимита устройств до {new_limit}",
        return_url=return_url,
        metadata=meta,
        email=email,
    )
