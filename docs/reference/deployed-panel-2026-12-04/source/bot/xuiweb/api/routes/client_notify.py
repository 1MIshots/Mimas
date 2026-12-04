"""POST /api/client/notify/{id} — APP_SECRET."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_notify import notify_client

router = APIRouter(tags=["secret-api"])


@router.post("/api/client/notify/{id}", response_class=JSONResponse)
async def api_client_notify(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Сервисное сообщение клиенту: Telegram и/или письмо.

    Автоопределение ``id`` как у ``/api/client/info``. Нужен токен с правом
    записи (APP_SECRET или токен scope=full): сообщение уходит от имени бота.

    Запрос::

        POST /api/client/notify/123456789
        Authorization: Bearer <APP_SECRET>
        Content-Type: application/json

        {"text": "<b>Привет</b>", "channels": ["telegram"],
         "email_subject": "…", "email_html": "…", "parse_mode": "HTML"}

    ``channels`` по умолчанию — оба. ``parse_mode`` — HTML или null.

    Ответ 200::

        {"ok": true, "sent": true, "telegram_id": 123456789,
         "telegram": {"sent": true, "reason": null},
         "email": {"sent": false, "reason": "no_email"}}

    Причины: ``no_telegram`` (веб-пользователь без Telegram),
    ``telegram_failed`` (заблокировал бота и т.п.), ``no_email``, ``email_failed``.

    Ошибки: 400 — нет JSON или кривой id; 404 — клиента нет; 422 — пустой
    текст, длиннее 4096, неизвестный канал или parse_mode.
    """
    try:
        body = await request.json()
    except Exception:
        body = None
    payload, status = await notify_client(client_id, body)
    return JSONResponse(payload, status_code=status)
