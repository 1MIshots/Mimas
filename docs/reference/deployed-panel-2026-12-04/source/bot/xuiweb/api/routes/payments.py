"""GET /api/payments — выгрузка платежей (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..payments_export import fetch_payments_export

router = APIRouter(tags=["secret-api"])


@router.get("/api/payments", response_class=JSONResponse)
async def api_payments_export(
    date_from: str | None = Query(None, alias="from", description="Начало периода, YYYY-MM-DD (UTC, включительно)"),
    date_to: str | None = Query(None, alias="to", description="Конец периода, YYYY-MM-DD (UTC, включительно)"),
    status: str | None = Query(None, description="Статус: succeeded, pending, processing, failed, canceled"),
    method: str | None = Query(
        None,
        description="Метод: yookassa, platega, paydex, wata, wata2, yoomoney, cryptobot, tgstar, usdt",
    ),
    _: None = Depends(require_app_secret),
):
    """Выгрузка платежей из таблицы ``payments``.

    Без параметров — все платежи. Фильтры можно комбинировать:
    период (``from`` / ``to``), статус и метод оплаты.

    День берётся из первых 10 символов ``created_at`` (UTC).
    ``method`` определяется по префиксу ``payment_id``
    (``PLATEGA_``, ``WATA_``, ``WATA2_``, …). У YooKassa префикса нет:
    в ``payment_id`` лежит UUID, метод узнаётся по ``metadata.yookassa_shop_id``
    или по ``metadata.payment_method``. В каждой строке есть поле ``method``.
    ``metadata_json`` отдаётся разобранным полем ``metadata``.
    Сортировка: ``created_at`` по убыванию.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/payments?from=2026-10-01&to=2026-10-23&status=succeeded&method=yookassa HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Вся история:
        GET /api/payments HTTP/1.1

    Ответ 200::
        {
          "ok": true,
          "filters": {"from": "2026-10-01", "to": "2026-10-23", "status": "succeeded", "method": "yookassa"},
          "count": 1,
          "payments": [
            {
              "payment_id": "YK_abc",
              "telegram_id": 123456789,
              "amount": 300.0,
              "currency": "RUB",
              "status": "succeeded",
              "method": "yookassa",
              "created_at": "2026-10-02T10:00:00+00:00",
              "metadata": {"payment_type": "REDACTED_CONFIG_VALUE"}
            }
          ]
        }

    Ошибки:
        400 — ``{"ok": false, "error": "invalid from"}`` / ``invalid to`` /
        ``from is after to`` / ``unknown method``
        401 — ``{"detail": "Unauthorized"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    body, code = await fetch_payments_export(
        date_from=date_from,
        date_to=date_to,
        status=status,
        method=method,
    )
    return JSONResponse(body, status_code=code)
