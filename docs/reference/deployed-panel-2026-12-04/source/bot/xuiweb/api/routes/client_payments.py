"""GET /api/client/payments/{id} — все платежи клиента (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_payments_fetch import fetch_client_payments_payload

router = APIRouter(tags=["secret-api"])


@router.get("/api/client/payments/{id}", response_class=JSONResponse)
async def api_client_payments(
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Все платежи клиента из таблицы ``payments`` (любой статус).

    Автоопределение ``id`` как у ``/api/client/info``:
    - только цифры → ``telegram_id``
    - иначе → ``xui_client_uuid`` / ``remnawave_short_uuid``

    ``metadata_json`` отдаётся разобранным полем ``metadata``.
    Сортировка: ``created_at`` по убыванию.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/client/payments/123456789 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "count": 1,
          "payments": [
            {
              "payment_id": "yk_abc",
              "telegram_id": 123456789,
              "amount": 300.0,
              "currency": "RUB",
              "status": "succeeded",
              "created_at": "2026-08-25T10:00:00+00:00",
              "pwa_notified": 0,
              "metadata": {"payment_type": "REDACTED_CONFIG_VALUE", "tariff_id": 1}
            }
          ]
        }

    Ошибки:
        400 — ``{"ok": false, "error": "invalid identifier"}``
        401 — ``{"detail": "Unauthorized"}``
        404 — ``{"ok": false, "error": "client not found"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    body, status = await fetch_client_payments_payload(client_id)
    return JSONResponse(body, status_code=status)
