"""POST /api/client/block/{id} и /api/client/unblock/{id} — APP_SECRET."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_block import block_client, unblock_client

router = APIRouter(tags=["secret-api"])


async def _json_body(request: Request):
    content_type = (request.headers.get('content-type') or '').lower()
    if 'application/json' not in content_type:
        return None
    try:
        return await request.json()
    except Exception:
        return None


@router.post("/api/client/block/{id}", response_class=JSONResponse)
async def api_client_block(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Блокирует клиента: Remnawave disable, ``is_blocked=1``, причина, сброс флагов уведомлений.

    Автоопределение ``id`` как у ``/api/client/info``.
    Причина обязательна: готовый пункт модалки или свой текст.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /api/client/block/123456789 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"reason": "Шаринг подписок"}

    Ответ 200::
        {
          "ok": true,
          "action": "blocked",
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "reason_block": "Шаринг подписок",
          "remnawave_disabled": true,
          "remnawave_error": null
        }

    Ошибки:
        400 — ``{"ok": false, "error": "reason is required"}``
            / ``invalid identifier`` / ``user_already_blocked``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    payload, status = await block_client(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/unblock/{id}", response_class=JSONResponse)
async def api_client_unblock(
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Снимает блокировку: ``is_blocked=0``, причина очищается, Remnawave enable.

    Если срок подписки ещё не вышел, ``restored=true`` после включения в панели.
    Истёкшая подписка в панели включается, но ``restore_error`` сообщает, что срок прошёл.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /api/client/unblock/123456789 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200::
        {
          "ok": true,
          "action": "unblocked",
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "restored": true,
          "restore_error": null,
          "remnawave_enabled": true,
          "remnawave_error": null
        }

    Ошибки:
        400 — ``{"ok": false, "error": "invalid identifier"}``
            / ``user_not_blocked``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    payload, status = await unblock_client(client_id)
    return JSONResponse(payload, status_code=status)
