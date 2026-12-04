"""GET /api/tariffs — тарифы продления из таблицы tariffs (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..tariffs_fetch import fetch_renewal_tariffs

router = APIRouter(tags=["secret-api"])


@router.get("/api/tariffs", response_class=JSONResponse)
async def api_renewal_tariffs(
    active: int | None = Query(None, description="1 — только активные (is_active=1)"),
    payment_method: str | None = Query(
        None,
        description="Фильтр метода оплаты: yookassa, platega, wata, tgstar, cryptobot, yoomoney",
    ),
    _: None = Depends(require_app_secret),
):
    """Тарифы продления из таблицы ``tariffs``.

    Это линейка подписки/продления (не докупка GB — ``traffic_topup_tariffs``).
    По умолчанию все строки, включая выключенные. ``?active=1`` — только активные.

    ``?payment_method=yookassa`` — тарифы этого метода плюс универсальные
    (``all`` / ``both`` / пусто), как в магазине бота и кабинета.

    Без фильтра в ``by_payment_method`` тарифы сгруппированы по колонке
    ``payment_method``.

    Сортировка: ``sort_order``, затем ``id``. Все колонки строки как в БД.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/tariffs?payment_method=yookassa HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200::
        {
          "ok": true,
          "payment_method": "yookassa",
          "count": 2,
          "tariffs": [
            {
              "id": 1,
              "name": "30 дней",
              "days": 30,
              "price": 300.0,
              "currency": "RUB",
              "is_active": 1,
              "sort_order": 0,
              "description": "",
              "traffic_gb": 0,
              "limit_ip": 1,
              "payment_method": "yookassa"
            }
          ]
        }

    Ошибки:
        401 — ``{"detail": "Unauthorized"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    body, status = await fetch_renewal_tariffs(
        active_only=active == 1,
        payment_method=payment_method,
    )
    return JSONResponse(body, status_code=status)
