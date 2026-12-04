"""GET /api/business/stats/today — платежи, регистрации и подключения за сегодня (UTC)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..business_stats_fetch import fetch_today_business_stats

router = APIRouter(tags=["secret-api"])


@router.get("/api/business/stats/today", response_class=JSONResponse)
async def api_business_stats_today(_: None = Depends(require_app_secret)):
    """Бизнес-метрики за текущие UTC-сутки (как на дашборде).

    Auth: APP_SECRET из .env (корень проекта).
    Заголовок: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/business/stats/today HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200::
        {
          "payments_today": {"count": 5, "sum_rub": 1500.0},
          "registrations_today": {"count": 3},
          "connected_today": {"count": 1}
        }

    Платежи: только ``status = succeeded``, ``currency = RUB``.
    Регистрации: ``date(created_at) = date('now')`` UTC, без заблокированных (если есть колонка).
    Подключения: те же регистрации, у кого уже есть трафик
    (``total_bytes`` или ``total_total_bytes`` больше нуля).

    Ошибки:
        401 — секрет не передан или неверный::
            {"detail": "Unauthorized"}
        503 — APP_SECRET не задан в .env::
            {"detail": "APP_SECRET is not configured in .env"}
    """
    stats = await fetch_today_business_stats()
    return JSONResponse(stats)
