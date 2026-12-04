"""GET /api/version — версия проекта из config.APP_VERSION."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..config import read_project_version

router = APIRouter(tags=["secret-api"])


@router.get("/api/version", response_class=JSONResponse)
async def api_version(_: None = Depends(require_app_secret)):
    """Версия RM-Only из корневого config.APP_VERSION.

    Auth: APP_SECRET из .env (корень проекта).
    Заголовок: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/version HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200:
        {"version": "RM-Only 1.6 dev (056)"}

    Ошибки:
        401 — секрет не передан или неверный::
            {"detail": "Unauthorized"}
        503 — APP_SECRET не задан в .env::
            {"detail": "APP_SECRET is not configured in .env"}
    """
    return JSONResponse({"version": read_project_version()})
