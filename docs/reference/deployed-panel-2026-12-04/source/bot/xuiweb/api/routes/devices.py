"""GET /api/devices/{uuid} и /api/devices/{uuid}/all — APP_SECRET."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..device_fetch import (
    fetch_clients_by_hwid,
    fetch_devices_payload,
    fetch_devices_preview_payload,
)

router = APIRouter(tags=["secret-api"])


@router.get("/api/devices/preview/{uuids}", response_class=JSONResponse)
async def api_devices_preview(uuids: str, _: None = Depends(require_app_secret)):
    """Пакет устройств с HWID, до 15 значений через запятую.

    Каждое значение — UUID подписки или Telegram ID.
    Неизвестный Telegram ID остаётся в ``items`` с ``error``, код ответа всё равно 200.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/devices/preview/uuid1,uuid2 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200:
        {"items": [{"lookup": {"by": "telegram_id", "value": "123456789"}, "telegram_id": 123456789, "uuid": "uuid1", "count": 1, "devices": [{"hwid": "abc", "os": "Android"}]}], "total": 1}

    Ошибки:
        400 — пустой список или больше 15 uuid::
            {"error": "invalid uuids"}
        503 — модуль устройств недоступен или база бота недоступна::
            {"error": "devices module not available"}
    """
    body, status = await fetch_devices_preview_payload(uuids)
    return JSONResponse(body, status_code=status)


@router.get("/api/devices/hwid/{hwid}", response_class=JSONResponse)
async def api_devices_by_hwid(hwid: str, _: None = Depends(require_app_secret)):
    """Клиенты, привязанные к HWID. Их может быть несколько.

    У каждого: Telegram ID, ``xui_client_uuid``, дата регистрации (``created_at``),
    дата окончания подписки, трафик за всё время и за сутки из базы бота
    (``total_total_bytes`` и ``total_bytes``).

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/devices/hwid/abc123 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200:
        {"ok": true, "hwid": "abc123", "count": 1, "clients": [{"telegram_id": 123456789, "xui_client_uuid": "00000000-0000-4000-8000-000000000000", "created_at": "2026-01-15T10:00:00+00:00", "REDACTED_CONFIG_VALUE_end_date": "2026-12-01T00:00:00+00:00", "traffic_total_bytes": 10737418240, "traffic_today_bytes": 104857600}]}

    Ошибки:
        400 — пустой HWID::
            {"ok": false, "error": "invalid hwid"}
        503 — база устройств или бота недоступна::
            {"ok": false, "error": "devices module not available"}
        500 — ошибка чтения::
            {"ok": false, "error": "..."}
    """
    body, status = await fetch_clients_by_hwid(hwid)
    return JSONResponse(body, status_code=status)


@router.get("/api/devices/{uuid}/all", response_class=JSONResponse)
async def api_devices_all(uuid: str, _: None = Depends(require_app_secret)):
    """Все записи REDACTED_CONFIG_VALUE_access — с HWID и без.

    ``uuid`` в пути — UUID подписки или Telegram ID.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.
    Формат ответа как у GET /api/devices/{uuid}.

    Запрос:
        GET /api/devices/00000000-0000-4000-8000-000000000000/all HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200:
        {"uuid": "00000000-0000-4000-8000-000000000000", "count": 1, "devices": [{"hwid": "", "os": ""}]}

    Ошибки:
        503 — модуль устройств недоступен::
            {"error": "devices module not available"}
        500 — ошибка чтения::
            {"error": "..."}
    """
    body, status = await fetch_devices_payload(uuid, hwid_only=False)
    return JSONResponse(body, status_code=status)


@router.get("/api/devices/{uuid}", response_class=JSONResponse)
async def api_devices(uuid: str, _: None = Depends(require_app_secret)):
    """Устройства клиента — только записи с непустым HWID.

    ``uuid`` в пути — UUID подписки или Telegram ID.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/devices/00000000-0000-4000-8000-000000000000 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200:
        {"uuid": "00000000-0000-4000-8000-000000000000", "count": 1, "devices": [{"hwid": "abc123", "os": "Android", "model": "Samsung Galaxy S23", "app": "Happ"}]}

    Ошибки:
        503 — модуль устройств недоступен::
            {"error": "devices module not available"}
        500 — ошибка чтения::
            {"error": "..."}
    """
    body, status = await fetch_devices_payload(uuid, hwid_only=True)
    return JSONResponse(body, status_code=status)
