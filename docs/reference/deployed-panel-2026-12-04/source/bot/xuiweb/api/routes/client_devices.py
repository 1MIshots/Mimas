"""POST /api/client/deletedevices/{id} — удаление устройств клиента (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_devices_delete import delete_client_devices

router = APIRouter(tags=["secret-api"])


@router.post("/api/client/deletedevices/{id}", response_class=JSONResponse)
async def api_client_delete_devices(
    request: Request,
    client_id: str = Path(..., alias="id"),
    hwid: list[str] | None = Query(None, description="HWID устройства, можно несколько"),
    _: None = Depends(require_app_secret),
):
    """Удаляет устройства клиента из ``devices.db`` и снимает те же HWID в Remnawave, если панель доступна.

    Можно несколько HWID за раз (до 50). Локальное удаление не откатывается, если панель не ответила:
    смотрите ``remnawave_deleted``, ``remnawave_failed`` и ``remnawave_error``.

    Автоопределение ``id`` как у ``/api/client/info``:
    - только цифры → ``telegram_id``
    - иначе → ``xui_client_uuid`` / ``remnawave_short_uuid``

    HWID: JSON ``{"hwids": ["abc", "def"]}`` (или ``hwid``) либо query ``?hwid=abc``.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"hwids": ["abc123", "def456"]}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "uuid": "00000000-0000-4000-8000-000000000000",
          "count": 1,
          "deleted": ["abc123"],
          "not_found": ["def456"],
          "remnawave_deleted": ["abc123"],
          "remnawave_failed": [],
          "remnawave_error": null
        }

    Ошибки:
        400 — ``{"ok": false, "error": "hwids required"}``
            / ``invalid identifier`` / ``invalid hwid``
        401 — ``{"detail": "Unauthorized"}``
        404 — ``{"ok": false, "error": "client not found"}``
        503 — ``{"ok": false, "error": "devices database not available"}``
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

    payload, status = await delete_client_devices(
        client_id,
        body=body,
        query_hwids=hwid,
    )
    return JSONResponse(payload, status_code=status)
