"""GET /api/system/stats — CPU, RAM, диск."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..system_stats_fetch import get_system_stats

router = APIRouter(tags=["secret-api"])


@router.get("/api/system/stats", response_class=JSONResponse)
async def api_system_stats(_: None = Depends(require_app_secret)):
    """Системная нагрузка сервера xuiweb (как в админке на главной).

    Auth: APP_SECRET из .env (корень проекта).
    Заголовок: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/system/stats HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200::
        {
          "cpu_percent": 12.5,
          "cores": 4,
          "load1": 0.85,
          "mem_used_gb": 2.5,
          "mem_total_gb": 8.0,
          "mem_percent": 31.2,
          "disk_used_gb": 45.0,
          "disk_total_gb": 100.0,
          "disk_percent": 45.0
        }

    Ошибки:
        401 — секрет не передан или неверный::
            {"detail": "Unauthorized"}
        503 — APP_SECRET не задан в .env::
            {"detail": "APP_SECRET is not configured in .env"}
    """
    stats = await asyncio.to_thread(get_system_stats)
    return JSONResponse(stats)
