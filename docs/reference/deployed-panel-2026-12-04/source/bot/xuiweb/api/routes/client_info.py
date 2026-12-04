"""GET /api/client/info/{identifier} — сводка о клиенте (APP_SECRET)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..auth import require_app_secret
from ..client_info_fetch import fetch_client_info_payload

router = APIRouter(tags=["secret-api"])


@router.get("/api/client/info/{identifier}", response_class=JSONResponse)
async def api_client_info(identifier: str, _: None = Depends(require_app_secret)):
    """Все поля строки ``users`` + сводка платежей + трафик/сквады Remnawave.

    Автоопределение ``identifier``:
    - только цифры → ``telegram_id``
    - иначе → ``xui_client_uuid`` / ``remnawave_short_uuid``

    В ``user`` — все колонки таблицы users (в т.ч. ``online_at``,
    ``total_bytes`` за сутки, ``total_total_bytes`` за всё время).
    ``user.password_node`` — пароль ноды (Naive, TUIC, SSH). Имя для ноды —
    строка ``telegram_id``, UUID — ``xui_client_uuid``. ``null``, если пароль
    ещё не сгенерирован.

    ``payments_summary``: число успешных платежей и сумма в RUB за всё время.

    ``remnawave``: трафик панели и UUID internal squads. Если панель
    недоступна, карточка из БД всё равно отдаётся, ``remnawave.ok: false``.

    Auth: ``Authorization: Bearer <APP_SECRET>`` или ``X-App-Secret: <APP_SECRET>``.

    Запрос:
        GET /api/client/info/123456789 HTTP/1.1
        Host: REDACTED_CONFIG_VALUE:8282
        Authorization: Bearer a1b2c3…

    Ответ 200::
        {
          "ok": true,
          "lookup": {"by": "telegram_id", "value": "123456789"},
          "user": {
            "telegram_id": 123456789,
            "xui_client_uuid": "00000000-0000-4000-8000-000000000000",
            "password_node": "REDACTED",
            "limit_ip": 14
          },
          "payments_summary": {"successful_count": 12, "total_rub": 3600.0},
          "remnawave": {
            "ok": true,
            "user_id": 2059,
            "traffic": {
              "used_bytes": 1772084049,
              "lifetime_used_bytes": 107765169262,
              "limit_bytes": 0,
              "online_at": "2026-08-25T12:22:30.220000"
            },
            "internal_squads": [{"uuid": "aaaa-bbbb", "name": "Default"}],
            "internal_squad_uuids": ["aaaa-bbbb"]
          }
        }

    Ошибки:
        400 — ``{"ok": false, "error": "invalid identifier"}``
        401 — ``{"detail": "Unauthorized"}``
        404 — ``{"ok": false, "error": "client not found"}``
        503 — ``{"ok": false, "error": "database not available"}``
            или ``{"detail": "APP_SECRET is not configured in .env"}``
        500 — ``{"ok": false, "error": "..."}``
    """
    body, status = await fetch_client_info_payload(identifier)
    return JSONResponse(body, status_code=status)
