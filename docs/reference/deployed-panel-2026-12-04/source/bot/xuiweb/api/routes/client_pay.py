"""POST /api/client/{id}/pay — ссылка на оплату продления (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_pay import create_client_renew_payment

router = APIRouter(tags=["secret-api"])


@router.post("/api/client/{id}/pay", response_class=JSONResponse)
async def api_client_pay(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Создаёт платёж продления и отдаёт URL оплаты (YooKassa / Platega).

    xuiweb только находит клиента и проксирует на бот
    ``POST /api/renew/create-payment``. Дни не выдаёт — после оплаты
    срабатывает существующий webhook бота → ``grant_REDACTED_CONFIG_VALUE``.
    Флаги ``show_payment_*`` (вкл/выкл в боте и кабинете) не смотрим.

    Поиск ``id`` как у ``/api/client/info``:
    - только цифры → ``telegram_id``
    - иначе → ``xui_client_uuid`` / ``remnawave_short_uuid``

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /api/client/123456789/pay HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"tariff_id": 1, "payment_method": "yookassa", "return_url": "https://example.com/paid"}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "payment_id": "2d8c…",
          "payment_url": "https://yoomoney.REDACTED_SECRET_VALUE?orderId=…",
          "redirect": "https://yoomoney.REDACTED_SECRET_VALUE?orderId=…",
          "amount": 300.0,
          "currency": "RUB",
          "tariff_id": 1,
          "days": 30,
          "payment_method": "yookassa"
        }

    Ошибки:
        400 — ``{"ok": false, "error": "json body required"}``
            / ``payment_method is required`` / ``unknown payment method``
            / ``tariff_id is required`` / ``invalid tariff_id``
            / ``invalid return_url`` / ``invalid identifier``
            / ``tariff inactive`` / ``tariff does not allow this payment method``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"ok": false, "error": "account blocked"}``
        404 — ``{"ok": false, "error": "client not found"}``
            / ``{"ok": false, "error": "tariff not found"}``
        502 — ``{"ok": false, "error": "bot unavailable"}``
        503 — ``{"ok": false, "error": "database not available"}``
            / ``YooKassa is not configured`` / ``Platega is not configured``
            / ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "failed to create payment"}``
    """
    body = None
    content_type = (request.headers.get('content-type') or '').lower()
    if 'application/json' in content_type:
        try:
            body = await request.json()
        except Exception:
            body = None

    payload, status = await create_client_renew_payment(client_id, body=body)
    return JSONResponse(payload, status_code=status)
