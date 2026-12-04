"""Способ, которым клиент фактически оплатил (ЮKassa / Platega).

ЮKassa в webhook payment.succeeded кладёт объект payment_method.type.
Platega в callback CONFIRMED кладёт paymentMethod — целочисленный код.
В metadata платежа пишется нормализованный slug для иконки.
"""
from __future__ import annotations

PAID_INSTRUMENT_LABELS = {
    "sbp": "СБП",
    "crypto": "Криптовалюта",
    "bank_card": "Карта",
    "sberbank": "SberPay",
    "tinkoff_bank": "T-Pay",
    "yoomoney": "ЮMoney",
    "mir_pay": "Mir Pay",
    "alfa_pay": "Alfa Pay",
}

# Platega PaymentMethodInt: 2 СБП, 13 крипта. Остальные коды — как карта.
_PLATEGA_SBP = 2
_PLATEGA_CRYPTO = 13


def normalize_paid_instrument(value) -> str:
    slug = str(value or "").strip().lower().replace("-", "_")
    if slug in PAID_INSTRUMENT_LABELS:
        return slug
    return ""


def instrument_from_yookassa(payment_method) -> str:
    """Slug иконки по объекту payment_method из платежа ЮKassa."""
    if not isinstance(payment_method, dict):
        return ""
    ptype = str(payment_method.get("type") or "").strip().lower()
    card = payment_method.get("card") if isinstance(payment_method.get("card"), dict) else {}
    title = str(payment_method.get("title") or "").strip().lower()
    product = card.get("card_product") if isinstance(card.get("card_product"), dict) else {}
    product_name = f"{product.get('name') or ''} {product.get('code') or ''}".lower()

    if ptype in ("sberbank", "sberpay", "sber_pay"):
        return "sberbank"
    if ptype in ("tinkoff_bank", "tinkoff", "tpay"):
        return "tinkoff_bank"
    if ptype == "sbp":
        return "sbp"
    if ptype in ("yoo_money", "yoomoney", "yandex_money"):
        return "yoomoney"
    if ptype in ("alfa_pay", "alfabank", "alfa_bank"):
        return "alfa_pay"
    if ptype in ("mir_pay", "mirpay") or "mir pay" in title or "mirpay" in title:
        return "mir_pay"
    if "mir pay" in product_name or "mirpay" in product_name:
        return "mir_pay"
    if ptype == "bank_card":
        return "bank_card"
    return ""


def instrument_from_paydex(method) -> str:
    """Slug иконки по invoice.method Paydex: sbp, card, crypto."""
    text = str(method or "").strip().lower()
    if text == "sbp":
        return "sbp"
    if text == "card":
        return "bank_card"
    if text == "crypto":
        return "crypto"
    return ""


def instrument_from_platega(method) -> str:
    """Slug иконки по paymentMethod из callback Platega.

    2 — СБП, 13 — криптовалюта. Любой другой известный код — карта.
    """
    if method is None or method == "":
        return ""
    text = str(method).strip().lower()
    if text in ("sbp", "sbpqr", "сбп"):
        return "sbp"
    if text in ("crypto", "cryptocurrency", "криптовалюта"):
        return "crypto"
    try:
        code = int(method)
    except (TypeError, ValueError):
        return "bank_card"
    if code == _PLATEGA_SBP:
        return "sbp"
    if code == _PLATEGA_CRYPTO:
        return "crypto"
    return "bank_card"


def paid_instrument_from_metadata(metadata) -> str:
    if not isinstance(metadata, dict):
        return ""
    return normalize_paid_instrument(metadata.get("paid_instrument"))
