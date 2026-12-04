"""Данные для внешней админки (Remnawave Admin) — APP_SECRET или токен scope=read."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from ..admin_feed import DEVICES_MAX_LIMIT, MAX_LIMIT, fetch_admin_clients, fetch_admin_devices
from ..auth import require_app_secret

router = APIRouter(tags=["secret-api"])


@router.get("/api/admin/clients", response_class=JSONResponse)
async def api_admin_clients(
    offset: int = Query(0, ge=0),
    limit: int = Query(1000, ge=1, le=MAX_LIMIT),
    _: None = Depends(require_app_secret),
):
    """Снимок клиентов для контроля: оплаты, триал, гигабайты, блокировка.

    Постранично по ``telegram_id``; админка проходит все страницы и заменяет
    свою копию целиком.

    Ответ 200::

        {"ok": true, "total": 1520, "offset": 0, "limit": 1000,
         "exhausted_squad_uuids": ["…"], "trial_days": 3,
         "clients": [{
           "telegram_id": 123, "username": "…", "email": null,
           "registration_type": "telegram", "created_at": "…",
           "REDACTED_CONFIG_VALUE_end": "…", "is_blocked": false, "reason_block": null,
           "trial_used": true, "limit_ip": 1,
           "sub_uuid": "…", "short_uuid": "…", "remnawave_user_id": 3489,
           "password_node": "REDACTED",
           "paid": true, "buys_gb": false,
           "payments": {"count": 2, "sum_rub": 500.0, "last_at": "…",
                        "REDACTED_CONFIG_VALUE_count": 2, "traffic_count": 0,
                        "traffic_last_at": null, "devices_count": 0,
                        "traffic_gb_bought": 0.0, "gb_tariff": false,
                        "tariff": {"id": 2, "name": "Месяц", "days": 30,
                                   "traffic_gb": 0}}
         }]}

    ``password_node`` — пароль ноды (Naive, TUIC, SSH). ``null``, пока не
    сгенерирован. Имя для ноды — строка ``telegram_id``, UUID для TUIC —
    ``sub_uuid``.

    ``tariff`` — тариф последней оплаченной подписки (null — не платил или
    тариф удалён), ``traffic_gb_bought`` — сколько гигабайт докуплено всего.
    Остаток трафика админка берёт из панели (лимит минус расход).

    ``exhausted_squad_uuids`` — сквады, куда бот переводит при окончании
    гигабайт (NO LIMIT+): по ним админка понимает, что безлимит в панели —
    это «гигабайты кончились», а не ошибка.
    """
    payload, status = await fetch_admin_clients(offset, limit)
    return JSONResponse(payload, status_code=status)


@router.get("/api/admin/devices", response_class=JSONResponse)
async def api_admin_devices(
    after_id: int = Query(0, ge=0),
    limit: int = Query(2000, ge=1, le=DEVICES_MAX_LIMIT),
    _: None = Depends(require_app_secret),
):
    """Все устройства клиентов (записи с HWID) — админка ведёт по ним HWID-контроль.

    Постранично по ``id`` записи: следующую страницу просят с ``after_id`` =
    ``next_after_id`` прошлой, ``null`` — страница последняя. ``uuid`` —
    подписка, с которой пришло устройство: ``xui_client_uuid`` или
    ``remnawave_short_uuid`` клиента. Устройство сверх лимита бот не записывает,
    его здесь нет.

    Ответ 200::

        {"ok": true, "after_id": 0, "limit": 2000, "next_after_id": 2000,
         "devices": [{
           "id": 17, "uuid": "…", "hwid": "…", "os": "Android", "os_version": "14",
           "model": "SM-S911B", "user_agent": "Happ/3.1.2",
           "created_at": "2026-10-01 10:00:00", "access_time": "2026-10-26T08:00:00.123456",
           "telegram_id": 123, "short_uuid": "…", "remnawave_user_id": 3489
         }]}

    ``created_at`` — когда бот впервые увидел устройство, ``access_time`` — последнее
    обращение за подпиской (UTC). ``telegram_id``, ``short_uuid`` и
    ``remnawave_user_id`` — клиент, чья это подписка (null, если клиента нет):
    по ним админка находит юзера панели.
    """
    payload, status = await fetch_admin_devices(after_id, limit)
    return JSONResponse(payload, status_code=status)


@router.get("/api/admin/hwid-blocklist", response_class=JSONResponse)
async def api_admin_hwid_blocklist(_: None = Depends(require_app_secret)):
    """Активные записи чёрного списка HWID бота — для разового переноса в админку.

    Ответ 200::

        {"ok": true, "items": [{"hwid": "…", "reason": "…", "blocked_at": "…"}]}
    """
    try:
        from devices.database import get_db_connection
    except ImportError:
        return JSONResponse({'ok': True, 'items': []})
    items = []
    try:
        async with get_db_connection(read_only=True) as db:
            cursor = await db.execute(
                'SELECT hwid, reason, blocked_at FROM hwid_blocklist WHERE COALESCE(is_active, 1) = 1'
            )
            for hwid, reason, blocked_at in await cursor.fetchall():
                if str(hwid or '').strip():
                    items.append({'hwid': str(hwid).strip(), 'reason': reason or '', 'blocked_at': blocked_at})
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)}, status_code=500)
    return JSONResponse({'ok': True, 'items': items})
