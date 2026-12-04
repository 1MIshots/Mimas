"""POST /api/client/updatelimitdevices/{id} — смена лимита устройств (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_limit_update import update_client_device_limit

router = APIRouter(tags=["secret-api"])


@router.post("/api/client/updatelimitdevices/{id}", response_class=JSONResponse)
async def api_client_update_limit_devices(
    request: Request,
    client_id: str = Path(..., alias="id"),
    limit: int | None = Query(None, description="Новый лимит устройств, 0 = без лимита"),
    _: None = Depends(require_app_secret),
):
    """Меняет ``users.limit_ip`` и, если Remnawave доступна, ``hwidDeviceLimit`` в панели.

    ``0`` = без лимита. Если панель не ответила, лимит в базе уже записан:
    ``remnawave_updated`` будет ``false``, причина — в ``remnawave_error``.

    Автоопределение ``id`` как у ``/api/client/info``:
    - только цифры → ``telegram_id``
    - иначе → ``xui_client_uuid`` / ``remnawave_short_uuid``

    Лимит: JSON ``{"limit": 3}`` (или ``limit_ip``) либо query ``?limit=3``.
    ``0`` = без лимита.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"limit": 3}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "old_limit": 1,
          "new_limit": 3,
          "remnawave_updated": true,
          "remnawave_error": null
        }

    Ошибки:
        400 — ``{"ok": false, "error": "limit is required"}``
            / ``invalid identifier`` / ``limit cannot be negative``
        401 — ``{"detail": "Unauthorized"}``
        404 — ``{"ok": false, "error": "client not found"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    body = None
    content_type = (request.headers.get('content-type') or '').lower()
    if 'application/json' in content_type:
        try:
            body = await request.json()
        except Exception:
            body = None

    payload, status = await update_client_device_limit(
        client_id,
        body=body,
        query_limit=limit,
    )
    return JSONResponse(payload, status_code=status)
