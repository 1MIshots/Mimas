"""Срок подписки и гигабайты лимита. Логика модалки клиента, без уведомления."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_term import extend_days, extend_until, reduce_days, reduce_until
from ..client_traffic import add_traffic, reduce_traffic

router = APIRouter(tags=["secret-api"])


async def _json_body(request: Request):
    content_type = (request.headers.get('content-type') or '').lower()
    if 'application/json' not in content_type:
        return None
    try:
        return await request.json()
    except Exception:
        return None


@router.post("/api/client/extend/days/{id}", response_class=JSONResponse)
async def api_client_extend_days(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Продлевает подписку на целое число дней. Тот же ``grant_REDACTED_CONFIG_VALUE``, что кнопка в модалке.

    ``apply_default_squad=false``. Клиенту сообщение не отправляется.
    ``id`` — Telegram ID или UUID, как у ``/api/client/info``.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"days": 30}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "days": 30,
          "expires_at": "2026-11-06T12:00:00+00:00"
        }

    Ошибки:
        400 — ``{"ok": false, "error": "days must be a positive integer"}``
            / ``invalid identifier`` / ``user_blocked``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
        500 — ``{"ok": false, "error": "REDACTED_CONFIG_VALUE update failed"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await extend_days(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/extend/until/{id}", response_class=JSONResponse)
async def api_client_extend_until(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Ставит окончание подписки на переданную дату UTC. Тот же путь, что продление в модалке.

    Дата должна быть позже текущего окончания. Если срок уже прошёл — позже текущего времени.
    Дата в прошлом панелью не принимается: тогда окончание становится «сейчас + 5 секунд».
    Клиенту сообщение не отправляется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"expires_at": "2026-12-01T15:30:00+00:00"}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "expires_at": "2026-12-01T15:30:00+00:00",
          "requested_expires_at": "2026-12-01T15:30:00+00:00"
        }

    Ошибки:
        400 — ``{"ok": false, "error": "expires_at must be UTC ISO-8601"}``
            / ``expires_at must be later than the current end``
            / ``client has no REDACTED_CONFIG_VALUE`` / ``user_blocked`` / ``invalid identifier``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
        500 — ``{"ok": false, "error": "REDACTED_CONFIG_VALUE update failed"}``
        503 — ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await extend_until(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/reduce/days/{id}", response_class=JSONResponse)
async def api_client_reduce_days(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Уменьшает срок на целое число дней. Тот же ``grant_REDACTED_CONFIG_VALUE`` с отрицательными днями, что модалка.

    Если дата уходит в прошлое, панель ставит окончание через 5 секунд.
    Клиенту сообщение не отправляется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"days": 7}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "days": 7,
          "expires_at": "2026-10-30T12:00:00+00:00"
        }

    Ошибки:
        400 — ``{"ok": false, "error": "days must be a positive integer"}``
            / ``invalid identifier`` / ``user_blocked``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
        500 — ``{"ok": false, "error": "REDACTED_CONFIG_VALUE update failed"}``
        503 — ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await reduce_days(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/reduce/until/{id}", response_class=JSONResponse)
async def api_client_reduce_until(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Ставит окончание на более раннюю дату UTC. Тот же путь, что уменьшение в модалке.

    Дата должна быть раньше текущего окончания. Подписка должна быть ещё активна.
    Дата в прошлом сдвигается на «сейчас + 5 секунд». Клиенту сообщение не отправляется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"expires_at": "2026-10-20T00:00:00+00:00"}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "expires_at": "2026-10-20T00:00:00+00:00",
          "requested_expires_at": "2026-10-20T00:00:00+00:00"
        }

    Ошибки:
        400 — ``{"ok": false, "error": "expires_at must be earlier than the current end"}``
            / ``REDACTED_CONFIG_VALUE is not active`` / ``user_blocked`` / ``invalid identifier``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
        500 — ``{"ok": false, "error": "REDACTED_CONFIG_VALUE update failed"}``
        503 — ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await reduce_until(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/traffic/add/{id}", response_class=JSONResponse)
async def api_client_traffic_add(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Добавляет гигабайты к лимиту Remnawave. Целые и дробные: ``10``, ``0.1``, ``5.5``.

    Как кнопка «добавить ГБ» в модалке: к текущему ``trafficLimitBytes`` прибавляется
    ``int(gb * 1024³)``. База бота не меняется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"gb": 5.5}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "gb": 5.5,
          "old_limit_bytes": 10737418240,
          "new_limit_bytes": 16642998272
        }

    Ошибки:
        400 — ``{"ok": false, "error": "gb must be a number greater than 0"}``
            / ``invalid identifier``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "client not found"}``
            / ``remnawave user not found``
        502 — ``{"ok": false, "error": "remnawave request failed"}``
        503 — ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await add_traffic(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)


@router.post("/api/client/traffic/reduce/{id}", response_class=JSONResponse)
async def api_client_traffic_reduce(
    request: Request,
    client_id: str = Path(..., alias="id"),
    _: None = Depends(require_app_secret),
):
    """Уменьшает лимит Remnawave на гигабайты. Целые и дробные: ``10``, ``0.1``, ``5.5``.

    Как кнопка «уменьшить ГБ» в модалке. Ниже нуля лимит не опускается.
    База бота не меняется.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        POST /REDACTED_SECRET_VALUE HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…
        Content-Type: application/json

        {"gb": 0.1}

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "telegram_id": 123456789,
          "gb": 0.1,
          "old_limit_bytes": 10737418240,
          "new_limit_bytes": 10630044058
        }

    Ошибки:
        400 — ``{"ok": false, "error": "gb must be a number greater than 0"}``
            / ``invalid identifier``
        401 — ``{"detail": "Unauthorized"}``
        403 — ``{"detail": "Read-only token"}``
        404 — ``{"ok": false, "error": "remnawave user not found"}``
        502 — ``{"ok": false, "error": "remnawave request failed"}``
        503 — ``{"detail": "APP_SECRET is not configured in .env"}``
    """
    payload, status = await reduce_traffic(client_id, await _json_body(request))
    return JSONResponse(payload, status_code=status)
