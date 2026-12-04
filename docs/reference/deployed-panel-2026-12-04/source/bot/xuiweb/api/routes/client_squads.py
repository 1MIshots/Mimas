"""Смена сквадов клиента. Поиск по Telegram ID или UUID."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_squads import add_squads, set_squads

router = APIRouter(tags=["secret-api"])


async def _json_body(request: Request):
    content_type = (request.headers.get('content-type') or '').lower()
    if 'application/json' not in content_type:
        return None
    try:
        return await request.json()
    except Exception:
        return None


@router.post("/api/client/squads/set/{id}", response_class=JSONResponse)
async def api_client_squads_set(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Полная смена сквадов Remnawave: текущие снимаются, остаются только переданные.

    ``id`` — Telegram ID или UUID. Несколько UUID через запятую в поле ``squads``.
    Клиенту сообщение не отправляется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /api/client/squads/set/123456789 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"squads": "00000000-0000-4000-8000-000000000000,00000000-0000-4000-8000-000000000000"}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "mode": "set",
          "previous_squads": ["00000000-0000-4000-8000-000000000000"],
          "squads": ["00000000-0000-4000-8000-000000000000", "00000000-0000-4000-8000-000000000000"],
          "added": ["00000000-0000-4000-8000-000000000000", "00000000-0000-4000-8000-000000000000"]
        }

    Ошибки:
        400 — ``{"ok": false, "error": "squads required"}`` / ``invalid squad uuid`` / ``invalid identifier``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}`` / ``remnawave user not found``
        502 — ``{"ok": false, "error": "remnawave request failed"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await set_squads(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/squads/add/{id}", response_class=JSONResponse)
async def api_client_squads_add(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Добавляет сквады к текущим. Уже назначенные не снимаются.

    ``id`` — Telegram ID или UUID. Несколько UUID через запятую в поле ``squads``.
    Клиенту сообщение не отправляется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /api/client/squads/add/123456789 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"squads": "00000000-0000-4000-8000-000000000000"}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "mode": "add",
          "previous_squads": ["00000000-0000-4000-8000-000000000000"],
          "squads": ["00000000-0000-4000-8000-000000000000", "00000000-0000-4000-8000-000000000000"],
          "added": ["00000000-0000-4000-8000-000000000000"]
        }

    Ошибки:
        400 — ``{"ok": false, "error": "squads required"}`` / ``invalid squad uuid`` / ``invalid identifier``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}`` / ``remnawave user not found``
        502 — ``{"ok": false, "error": "remnawave request failed"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await add_squads(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)
