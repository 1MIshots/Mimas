import os
import sys

# Корень проекта и xuiweb в sys.path — до локальных импортов (dedup, devices, …)
script_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(script_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import logging
import re
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import aiosqlite
import httpx
try:
    from remnawave import RemnawaveSDK
    from remnawave.exceptions import ApiError
    from remnawave.enums import ClientType as RemnawaveClientType
    REMNAWAVE_SDK_AVAILABLE = True
except ImportError:
    REMNAWAVE_SDK_AVAILABLE = False
import pytz
from fastapi import FastAPI, Request, Response, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse

from dedup.link_dedup import deduplicate_subscription_links, deduplicate_xray_configs
from dedup.link_host_stats import (
    TextLinkHostStatsSettings, apply_host_load, apply_host_load_xray, text_link_host_cache,
)
from dedup.link_host_stats_loop import run_link_host_stats_loop

try:
    from xuiweb.alkatras import (
        check_alkatras_eligibility,
        count_successful_payments_async,
        load_alkatras_settings,
    )
except ImportError:
    from alkatras import (  # type: ignore[no-redef]
        check_alkatras_eligibility,
        count_successful_payments_async,
        load_alkatras_settings,
    )
try:
    from xuiweb.abuse.trial_hwid import should_block_trial_hwid_abuse
except ImportError:
    from abuse.trial_hwid import should_block_trial_hwid_abuse  # type: ignore[no-redef]
try:
    from xuiweb import admin_devices, admin_gate
except ImportError:
    import admin_devices  # type: ignore[no-redef]
    import admin_gate  # type: ignore[no-redef]
from db_helpers import mint_or_refresh_subscription_portal_token

# Импорт для логирования доступа к подпискам
try:
    from devices.database import insert_access_record, get_hwid_list_for_uuid
    SUBSCRIPTION_LOG_AVAILABLE = True
except ImportError as e:
    SUBSCRIPTION_LOG_AVAILABLE = False
    logging.warning(f"Модуль devices не доступен, логирование устройств отключено: {e}")


# Справочник «код модели → маркетинговое имя» вынесен в отдельный пакет
# xuiweb/device_names — там же лежат devices.json (онлайн-кэш) и
# devices_overrides.json (ручные правки). Здесь импортируем только
# публичные функции, которые нужны run.py.
try:
    from xuiweb.device_names import (
        load_device_names,
        prettify_device_model,
        refresh_device_names_if_stale,
    )
except ImportError:
    # Запуск напрямую (`python xuiweb/run.py`): xuiweb может не быть на
    # sys.path, но script_dir уже добавлен — пробуем абсолютный импорт.
    from device_names import (  # type: ignore[no-redef]
        load_device_names,
        prettify_device_model,
        refresh_device_names_if_stale,
    )

try:
    from xuiweb.balancer import (
        apply_xray_balancer,
        is_xray_json_client,
        should_give_xray_json,
        BalancerOptions,
        NodeStatsSettings,
        node_stats_cache,
        parse_routing_config,
        parse_routing_pair,
    )
    from xuiweb.balancer.node_stats_loop import run_node_stats_loop
    XRAY_BALANCER_AVAILABLE = True
except ImportError:
    try:
        from balancer import (  # type: ignore[no-redef]
            apply_xray_balancer,
            is_xray_json_client,
            should_give_xray_json,
            BalancerOptions,
            NodeStatsSettings,
            node_stats_cache,
            parse_routing_config,
            parse_routing_pair,
        )
        from balancer.node_stats_loop import run_node_stats_loop  # type: ignore[no-redef]
        XRAY_BALANCER_AVAILABLE = True
    except ImportError as e:
        XRAY_BALANCER_AVAILABLE = False
        logging.warning(f"Модуль balancer недоступен: {e}")

        def is_xray_json_client(user_agent: str | None, allowed_markers=None) -> bool:
            if not user_agent:
                return False
            markers = allowed_markers if allowed_markers else ('happ', 'incy', 'v2raytun')
            if not markers:
                return False
            ua = user_agent.lower()
            return any(m in ua for m in markers)

        def should_give_xray_json(user_agent: str | None, **kwargs) -> bool:  # type: ignore[no-redef]
            return is_xray_json_client(user_agent, kwargs.get('allowed_markers'))


async def check_hwid_allowed(
    uuid: str,
    hwid: str,
    limit: int,
    *,
    os: str = '',
    model: str = '',
    user_agent: str = '',
    os_version: str = '',
) -> bool:
    """
    Проверяет, разрешён ли данный HWID для UUID с учётом лимита устройств.
    Возвращает True — разрешить, False — лимит исчерпан.

    Никакого отдельного кэша не нужно — REDACTED_CONFIG_VALUE_access уже является
    источником истины и содержит все данные.

    Алгоритм:
    1. Если HWID уже есть в REDACTED_CONFIG_VALUE_access → разрешаем (известное устройство).
    2. Android BRN-Node с той же моделью — тот же телефон. Новый HWID
       перезапишет старый при записи, слот лимита не занимается заново.
    3. Happ iOS: одно устройство той же модели и версии iOS, новая версия
       Happ выше — тот же телефон, HWID перезапишется. Два таких устройства
       не склеиваются.
    3. Если HWID новый → считаем уникальные HWID для UUID.
       Если count < limit → разрешаем (устройство будет залогировано после).
       Если count >= limit → блокируем.
    """
    try:
        from devices.database import get_db_connection, same_brn_android_device
        async with get_db_connection(read_only=True) as db:
            # Шаг 1: HWID уже знакомый?
            cursor = await db.execute(
                "SELECT 1 FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND hwid = ? LIMIT 1",
                (uuid, hwid)
            )
            if await cursor.fetchone():
                return True  # известное устройство — всегда пропускаем

            if await same_brn_android_device(db, uuid, os, model, user_agent, hwid):
                return True

            if (await get_db_setting_async('happ_ios_hwid_rebind_enabled', '0')) == '1':
                from devices.database import same_happ_ios_device
                if await same_happ_ios_device(db, uuid, os, model, os_version, user_agent, hwid):
                    return True

            # Шаг 2: считаем уникальные HWID этого UUID
            cursor = await db.execute(
                """
                SELECT COUNT(DISTINCT hwid) FROM REDACTED_CONFIG_VALUE_access
                WHERE uuid = ?
                  AND hwid IS NOT NULL AND hwid != '' AND hwid != '-'
                """,
                (uuid,)
            )
            row = await cursor.fetchone()
            count = row[0] if row else 0

            if count < limit:
                return True  # есть свободный слот — разрешаем новое устройство

            logging.info(
                f"[HWID] Лимит {limit} исчерпан для {uuid} "
                f"(занято {count}), hwid={hwid[:16]}... заблокирован"
            )
            return False
    except Exception as e:
        logging.warning(f"[HWID] Ошибка проверки hwid для {uuid}: {e}")
        return True  # при ошибке БД — не блокируем

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Инициализация HTTP-клиента с connection pooling для 1000+ одновременных соединений"""
    load_device_names()

    if SUBSCRIPTION_LOG_AVAILABLE:
        try:
            from devices.database import init_database as init_devices_db
            await init_devices_db(start_writer=True)
        except Exception as e:
            logging.warning(f"Не удалось инициализировать БД устройств: {e}")

    limits = httpx.Limits(max_keepalive_connections=2000, max_connections=10000, keepalive_expiry=60.0)
    http_client = httpx.AsyncClient(timeout=15.0, verify=False, limits=limits)
    app.state.http_client = http_client
    logging.info("HTTP-клиент инициализирован (max_connections=10000, keepalive=2000)")

    # Подтягиваем справочник моделей в фоне — старт сервиса не блокируется.
    devices_refresh_task = asyncio.create_task(refresh_device_names_if_stale(http_client))

    node_stats_task = None
    if XRAY_BALANCER_AVAILABLE:
        async def _node_stats_settings_loader():
            return await _load_node_stats_settings()

        async def _node_stats_remnawave_loader():
            return (
                await get_db_setting_async('remnawave_base_url'),
                await get_db_setting_async('remnawave_api_token'),
            )

        node_stats_task = asyncio.create_task(
            run_node_stats_loop(
                get_settings=_node_stats_settings_loader,
                get_remnawave=_node_stats_remnawave_loader,
                http_client=http_client,
            )
        )
        logging.info('Фоновый опрос node_stats запущен')

    link_host_stats_task = None

    async def _link_host_stats_settings_loader():
        return await _load_text_link_host_stats_settings()

    async def _link_host_remnawave_loader():
        return (
            await get_db_setting_async('remnawave_base_url'),
            await get_db_setting_async('remnawave_api_token'),
        )

    link_host_stats_task = asyncio.create_task(
        run_link_host_stats_loop(
            get_settings=_link_host_stats_settings_loader,
            get_remnawave=_link_host_remnawave_loader,
            http_client=http_client,
        )
    )
    logging.info('Фоновый опрос link_host_stats запущен')

    try:
        yield
    finally:
        if link_host_stats_task is not None:
            link_host_stats_task.cancel()
            try:
                await link_host_stats_task
            except (asyncio.CancelledError, Exception):
                pass
        if node_stats_task is not None:
            node_stats_task.cancel()
            try:
                await node_stats_task
            except (asyncio.CancelledError, Exception):
                pass
        if not devices_refresh_task.done():
            devices_refresh_task.cancel()
            try:
                await devices_refresh_task
            except (asyncio.CancelledError, Exception):
                pass
        await http_client.aclose()
        logging.info("HTTP-клиент закрыт")


app = FastAPI(
    title="Subscription API",
    description="Асинхронный сервис для выдачи VPN подписок (Remnawave)",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url="/openapi.json",
    lifespan=lifespan
)

try:
    from xuiweb.api import router as secret_api_router
except ImportError:
    from api import router as secret_api_router  # type: ignore[no-redef]

app.include_router(secret_api_router)


def _openapi_secret_api():
    """Схема только защищённого xuiweb/api (тег secret-api)."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi
    schema = get_openapi(
        title="xuiweb API",
        version="1.0.0",
        description="Защищённое API xuiweb. Auth: APP_SECRET.",
        routes=app.routes,
    )
    kept_paths = {}
    for path, item in (schema.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        ops = {}
        for method, op in item.items():
            if not isinstance(op, dict):
                continue
            if "secret-api" in (op.get("tags") or []):
                ops[method] = op
        if ops:
            kept_paths[path] = ops
    schema["paths"] = kept_paths
    app.openapi_schema = schema
    return schema


app.openapi = _openapi_secret_api

# script_dir уже определен выше для sys.path
DATABASE_NAME = os.path.join(parent_dir, 'vpn_bot.db')

# Протоколы, разрешённые из Remnawave
# hy2:// — синоним hysteria2:// (используется в части клиентов / шаблонов).
REMNAWAVE_ALLOWED_PROTOCOLS = ('vless://', 'ss://', 'trojan://', 'hysteria2://', 'hy2://')

def _filter_remnawave_links(links: list) -> list:
    """Оставляет только ссылки с разрешёнными протоколами."""
    if not links:
        return []
    return [ln for ln in links if isinstance(ln, str) and ln.strip().startswith(REMNAWAVE_ALLOWED_PROTOCOLS)]


# Клиент → subpage шлёт X-HWID / X-Device-OS / …; subpage кладёт их в X-Forwarded-*.
# В Remnawave уходит исходное имя заголовка + User-Agent + IP.
_RW_DEVICE_HEADER_ALIASES = (
    ('X-HWID', ('x-forwarded-hwid', 'x-hwid')),
    ('X-Device-OS', ('x-forwarded-device-os', 'x-device-os')),
    ('X-Ver-OS', ('x-forwarded-ver-os', 'x-ver-os')),
    ('X-Device-Model', ('x-forwarded-device-model', 'x-device-model')),
)
_RW_DUMMY_USER_AGENTS = ('python-httpx', 'python-requests', 'python-urllib')


def _rw_client_ip_from_request(request: Request) -> str:
    forwarded = (request.headers.get('x-forwarded-for') or '').strip()
    if forwarded:
        ip = forwarded.split(',')[0].strip()
        if ip and ip.lower() != 'unknown':
            return ip
    real_ip = (request.headers.get('x-real-ip') or '').strip()
    if real_ip and real_ip.lower() != 'unknown':
        return real_ip
    if request.client and request.client.host:
        host = request.client.host.strip()
        if host and host.lower() != 'unknown':
            return host
    return ''


def _rw_client_user_agent_from_request(request: Request) -> str:
    # Subpage кладёт оригинальный UA клиента в X-Forwarded-User-Agent
    # (свой User-Agent при браузере подменяет на Chrome).
    forwarded = (request.headers.get('x-forwarded-user-agent') or '').strip()
    if forwarded:
        return forwarded
    ua = (request.headers.get('user-agent') or '').strip()
    if not ua:
        return ''
    low = ua.lower()
    if any(low.startswith(dummy) for dummy in _RW_DUMMY_USER_AGENTS):
        return ''
    return ua


def _plain_device_header(raw: str, *, hwid: bool = False, limit: int = 512) -> str:
    """Заголовки клиента: HWID с тегом отбрасываем, в остальных вырезаем кавычки и скобки."""
    from devices.database import clean_device_text, clean_logged_hwid
    if hwid:
        return clean_logged_hwid(raw)
    return clean_device_text(raw, limit)


def _rw_device_headers_from_request(request: Request | None) -> dict[str, str]:
    if request is None:
        return {}
    out: dict[str, str] = {}
    limits = {'X-HWID': 256, 'X-Device-OS': 64, 'X-Ver-OS': 64, 'X-Device-Model': 128}
    for dest, sources in _RW_DEVICE_HEADER_ALIASES:
        for src in sources:
            val = (request.headers.get(src) or '').strip()
            if val:
                out[dest] = _plain_device_header(val, hwid=(dest == 'X-HWID'), limit=limits.get(dest, 128))
                break
    user_agent = _plain_device_header(_rw_client_user_agent_from_request(request), limit=512)
    if user_agent:
        out['User-Agent'] = user_agent
    client_ip = _plain_device_header(_rw_client_ip_from_request(request), limit=64)
    if client_ip:
        out['X-Forwarded-For'] = client_ip
        out['X-Real-IP'] = client_ip
    return out


def _rw_merge_device_headers(base: dict[str, str], device_headers: dict | None) -> dict[str, str]:
    headers = dict(base)
    if device_headers:
        for key, val in device_headers.items():
            if val:
                headers[str(key)] = str(val)
    return headers


async def _rw_sync_device_headers(request: Request | None) -> dict[str, str]:
    """HWID и IP клиента всегда уходят в Remnawave, если панель их примет."""
    return _rw_device_headers_from_request(request)


def _log_rw_hwid_headers_forwarded(
    path: str,
    short_uuid: str,
    device_headers: dict | None,
    response=None,
) -> None:
    """Лог ухода HWID-заголовков в Remnawave (только если sync вкл и заголовки реально в запросе)."""
    if not device_headers:
        return
    keys = [str(k) for k, v in device_headers.items() if v]
    if not keys:
        return
    hwid = str(device_headers.get('X-HWID') or '')
    hwid_s = (hwid[:16] + '…') if len(hwid) > 16 else (hwid or '—')
    os_name = device_headers.get('X-Device-OS') or '—'
    model = device_headers.get('X-Device-Model') or '—'
    rw_flags = ''
    if response is not None:
        try:
            flags = []
            for k in ('x-hwid-active', 'x-hwid-not-supported', 'x-hwid-max-devices-reached', 'x-hwid-limit'):
                val = response.headers.get(k)
                if val:
                    flags.append(f'{k}={val}')
            rw_flags = f' rw=[{", ".join(flags) or "нет x-hwid-*"}]'
        except Exception:
            pass
    note = ''
    if path == '/info':
        note = ' — /info устройство не пишет, только отдаёт карточку'
    logging.info(
        f"[REMNAWAVE] HWID sync: заголовки ушли в {path} HTTP 200 "
        f"short={short_uuid} hwid={hwid_s} os={os_name} model={model} keys=[{', '.join(keys)}]{rw_flags}{note}"
    )


async def _rw_register_hwid_via_sub(short_uuid: str, device_headers: dict | None) -> None:
    """Remnawave пишет устройство только на GET /sub/{uuid}, не на /info.

    Заголовки устройства уже собраны. Если Remnawave недоступна, запись просто не состоится.
    """
    if not short_uuid or not device_headers or not device_headers.get('X-HWID'):
        return
    extra = _rw_merge_device_headers({}, device_headers)
    timeout = 6.0
    try:
        sdk = await _remnawave_sdk.get()
        if sdk:
            resp = await sdk.subscription.client.get(
                f'/sub/{short_uuid}',
                headers=extra,
                timeout=timeout,
            )
            if 200 <= resp.status_code < 300:
                _log_rw_hwid_headers_forwarded('/sub', short_uuid, device_headers, resp)
                return
            logging.warning(
                f"[REMNAWAVE] HWID sync: /sub status={resp.status_code} short={short_uuid}"
            )
    except Exception as e:
        logging.warning(f"[REMNAWAVE] HWID sync: SDK /sub ошибка: {type(e).__name__}: {e}")

    remnawave_base_url = await get_db_setting_async('remnawave_base_url')
    if not remnawave_base_url:
        return
    try:
        api_url = f"{remnawave_base_url.rstrip('/')}/api/sub/{short_uuid}"
        headers = dict(extra)
        token = await get_db_setting_async('remnawave_api_token')
        if token:
            headers['Authorization'] = f'Bearer {token}'
        async with httpx.AsyncClient(timeout=timeout, verify=False) as client:
            resp = await client.get(api_url, headers=headers)
        if 200 <= resp.status_code < 300:
            _log_rw_hwid_headers_forwarded('/sub', short_uuid, device_headers, resp)
            return
        logging.warning(
            f"[REMNAWAVE] HWID sync: HTTP /sub status={resp.status_code} short={short_uuid}"
        )
    except Exception as e:
        logging.warning(f"[REMNAWAVE] HWID sync: HTTP /sub ошибка: {type(e).__name__}: {e}")


async def _lookup_local_rw_user_refs(uuid: str) -> dict:
    uuid_norm = (uuid or '').strip().lower()
    if not uuid_norm:
        return {}
    conn = await _get_db_connection()
    if not conn:
        return {}
    try:
        async with conn.cursor() as cur:
            await cur.execute("PRAGMA table_info(users)")
            columns = {col[1] for col in await cur.fetchall()}
            select_parts = [
                'remnawave_user_id' if 'remnawave_user_id' in columns else 'NULL as remnawave_user_id',
                'remnawave_short_uuid' if 'remnawave_short_uuid' in columns else 'NULL as remnawave_short_uuid',
                'remnawave_username' if 'remnawave_username' in columns else 'NULL as remnawave_username',
            ]
            match_parts = ["LOWER(COALESCE(xui_client_uuid, '')) = ?"]
            params = [uuid_norm]
            if 'remnawave_short_uuid' in columns:
                match_parts.append("LOWER(COALESCE(remnawave_short_uuid, '')) = ?")
                params.append(uuid_norm)
            await cur.execute(
                f"SELECT {', '.join(select_parts)} FROM users WHERE {' OR '.join(match_parts)} LIMIT 1",
                params,
            )
            row = await cur.fetchone()
            if not row:
                return {}
            return {
                'remnawave_user_id': row[0],
                'remnawave_short_uuid': row[1],
                'remnawave_username': row[2],
            }
    except Exception as e:
        logging.warning(f"[devices] Не удалось найти Remnawave-ссылку для {uuid}: {e}")
        return {}
    finally:
        await conn.close()


async def _resolve_rw_user_id_for_hwid(uuid: str) -> int | None:
    refs = await _lookup_local_rw_user_refs(uuid)
    raw_id = refs.get('remnawave_user_id')
    if raw_id is not None:
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            pass

    sdk = await _remnawave_sdk.get()
    if not sdk:
        return None

    short_candidates: list[str] = []
    short = str(refs.get('remnawave_short_uuid') or '').strip()
    if short:
        short_candidates.append(short)
    uuid_raw = (uuid or '').strip()
    looks_full_uuid = len(uuid_raw) == 36 and uuid_raw.count('-') == 4
    if uuid_raw and uuid_raw not in short_candidates and not looks_full_uuid:
        short_candidates.append(uuid_raw)

    for short_uuid in short_candidates:
        try:
            user = await sdk.users.get_user_by_short_uuid(short_uuid)
            uid = getattr(user, 'id', None)
            if uid is not None:
                return int(uid)
        except Exception:
            continue

    username = str(refs.get('remnawave_username') or '').strip()
    if username:
        try:
            user = await sdk.users.get_user_by_username(username)
            uid = getattr(user, 'id', None)
            if uid is not None:
                return int(uid)
        except Exception:
            pass
    return None


async def _delete_hwid_from_remnawave(uuid: str, hwid: str, *, force: bool = False) -> None:
    """Снять HWID в Remnawave, если панель доступна. force оставлен для старых вызовов."""
    del force
    sdk = await _remnawave_sdk.get()
    if not sdk or not REMNAWAVE_SDK_AVAILABLE:
        logging.warning(f"[devices] Remnawave SDK недоступен, HWID не удалён в панели: uuid={uuid}")
        return
    user_id = await _resolve_rw_user_id_for_hwid(uuid)
    if user_id is None:
        logging.warning(f"[devices] Не найден userId Remnawave для uuid={uuid}, HWID в панели не удалён")
        return
    try:
        from remnawave.models import HWIDDeleteRequest
        await sdk.hwid.delete_hwid_to_user(HWIDDeleteRequest(user_id=int(user_id), hwid=hwid))
        logging.info(f"[devices] HWID удалён в Remnawave: userId={user_id} hwid={hwid[:20]}...")
    except Exception as e:
        logging.warning(f"[devices] Не удалось удалить HWID в Remnawave userId={user_id}: {e}")


def _parse_rw_info_body(response_text: str) -> dict | None:
    text = (response_text or '').strip()
    if not text:
        return None
    try:
        parsed_data = json.loads(text)
    except json.JSONDecodeError:
        try:
            parsed_data = json.loads(base64.b64decode(text).decode('utf-8'))
        except Exception:
            return None
    if isinstance(parsed_data, dict) and 'response' in parsed_data:
        inner = parsed_data['response']
        return inner if isinstance(inner, dict) else parsed_data
    return parsed_data if isinstance(parsed_data, dict) else None


def _map_rw_sdk_info(response) -> dict | None:
    if not response or not getattr(response, 'user', None):
        return None
    u = response.user
    return {
        'isFound': True,
        'links': response.links or [],
        'ssConfLinks': dict(response.ss_conf_links or {}),
        'REDACTED_CONFIG_VALUEUrl': response.subscription_url or '',
        'user': {
            'shortUuid': u.short_uuid,
            'username': u.username,
            'daysLeft': u.days_left,
            'trafficUsed': u.traffic_used,
            'trafficLimit': u.traffic_limit,
            'lifetimeTrafficUsed': u.lifetime_traffic_used,
            'trafficUsedBytes': u.traffic_used_bytes,
            'trafficLimitBytes': u.traffic_limit_bytes,
            'lifetimeTrafficUsedBytes': u.lifetime_traffic_used_bytes,
            'expiresAt': u.expires_at.isoformat() if u.expires_at else '',
            'isActive': u.is_active,
            'userStatus': str(u.user_status),
            'trafficLimitStrategy': str(u.traffic_limit_strategy),
        },
    }


class _SDKManager:
    """Кэшированный SDK-инстанс Remnawave для xuiweb."""
    def __init__(self):
        self._sdk = None
        self._base_url = None
        self._token = None
        self._lock = asyncio.Lock()

    async def get(self) -> 'RemnawaveSDK | None':
        if not REMNAWAVE_SDK_AVAILABLE:
            return None
        base_url = await get_db_setting_async('remnawave_base_url')
        token = await get_db_setting_async('remnawave_api_token')
        if not base_url or not token:
            return None
        if self._sdk and self._base_url == base_url and self._token == token:
            return self._sdk
        async with self._lock:
            if self._sdk and self._base_url == base_url and self._token == token:
                return self._sdk
            try:
                self._sdk = RemnawaveSDK(base_url=base_url, token=token)
                self._base_url, self._token = base_url, token
                logging.info(f"[REMNAWAVE] SDK инициализирован для xuiweb: {base_url}")
            except Exception as e:
                logging.error(f"[REMNAWAVE] Ошибка инициализации SDK: {e}")
                self._sdk = None
            return self._sdk

    def reset(self):
        self._sdk = self._base_url = self._token = None

_remnawave_sdk = _SDKManager()



async def _get_db_connection():
    # 0001: Подключение к SQLite (read-only), настройка таймаутов
    # ВАЖНО: На read-only подключении PRAGMA journal_mode=WAL игнорируется SQLite,
    # но мы не устанавливаем его, чтобы не создавать путаницу.
    # WAL режим уже должен быть установлен процессами записи (бот, веб-админка).
    if not os.path.exists(DATABASE_NAME):
        logging.error(f"DATABASE NOT FOUND at path: {DATABASE_NAME}")
        return None
    try:
        conn = await aiosqlite.connect(f'file:{DATABASE_NAME}?mode=ro', uri=True, timeout=30)
        # Для read-only устанавливаем только busy_timeout
        # WAL режим уже установлен другими процессами
        await conn.execute("PRAGMA busy_timeout=30000;")
        return conn
    except aiosqlite.Error as e:
        logging.error(f"Failed to connect to database: {e}")
        return None

async def get_db_setting_async(key: str, default_value: str = None) -> str:
    # 0002: Получение настройки по ключу из таблицы settings
    try:
        from config import env_override_for_setting
        env_val = env_override_for_setting(key)
        if env_val:
            return env_val
    except Exception:
        if key == 'remnawave_api_token':
            env_val = (os.getenv('REDACTED_CONFIG_VALUE') or '').strip()
            if env_val:
                return env_val
    conn = await _get_db_connection()
    if not conn: return default_value
    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
            result = await cur.fetchone()
            return result[0] if result and result[0] else default_value
    finally:
        if conn: await conn.close()


def _parse_float_setting(raw: str | None, default: float) -> float:
    try:
        if raw in (None, ''):
            return default
        return float(raw)
    except (TypeError, ValueError):
        return default


def _parse_int_setting(raw: str | None, default: int) -> int:
    try:
        if raw in (None, ''):
            return default
        return int(float(raw))
    except (TypeError, ValueError):
        return default


async def _load_text_link_host_stats_settings() -> TextLinkHostStatsSettings:
    dedup_enabled = (await get_db_setting_async('sub_link_dedup_enabled', '0')) == '1'
    dedup_mode = (await get_db_setting_async('sub_link_dedup_mode', 'random') or 'random').strip().lower()
    load_enabled = (await get_db_setting_async('host_load_enabled', '0')) == '1'
    return TextLinkHostStatsSettings(
        enabled=load_enabled or (dedup_enabled and dedup_mode == 'online'),
        online_threshold=_parse_int_setting(
            await get_db_setting_async('sub_link_dedup_online_threshold'), 100,
        ),
        interval_sec=_parse_int_setting(
            await get_db_setting_async('sub_link_dedup_online_interval_sec'), 60,
        ),
    )


async def _load_node_stats_settings() -> 'NodeStatsSettings':
    if not XRAY_BALANCER_AVAILABLE:
        return NodeStatsSettings(enabled=False)
    enabled = (await get_db_setting_async('xray_balancer_node_stats_enabled', '0')) == '1'
    return NodeStatsSettings(
        enabled=enabled,
        max_users_per_gb=_parse_float_setting(
            await get_db_setting_async('xray_balancer_max_users_per_gb'), 50.0,
        ),
        max_users_per_cpu=_parse_float_setting(
            await get_db_setting_async('xray_balancer_max_users_per_cpu'), 80.0,
        ),
        node_load_threshold=_parse_float_setting(
            await get_db_setting_async('xray_balancer_node_load_threshold'), 1.0,
        ),
        interval_sec=_parse_int_setting(
            await get_db_setting_async('xray_balancer_node_stats_interval_sec'), 120,
        ),
    )


async def _load_xray_json_client_markers() -> tuple[str, ...]:
    markers: list[str] = []
    if (await get_db_setting_async('xray_json_client_happ', '1')) == '1':
        markers.append('happ')
    if (await get_db_setting_async('xray_json_client_incy', '1')) == '1':
        markers.append('incy')
    if (await get_db_setting_async('xray_json_client_v2raytun', '1')) == '1':
        markers.append('v2raytun')
    return tuple(markers)


async def _load_xray_json_client_policy() -> dict[str, str | tuple[str, ...]]:
    mode = (await get_db_setting_async('xray_json_client_mode', 'apps') or 'apps').strip().lower()
    if mode not in ('apps', 'all_except', 'only_list'):
        mode = 'apps'
    return {
        'mode': mode,
        'markers': await _load_xray_json_client_markers(),
        'ua_rules': (await get_db_setting_async('xray_json_client_ua_rules', '') or '').strip(),
    }


async def _load_balancer_options() -> 'BalancerOptions':
    from xuiweb.balancer.settings import parse_balancer_settings

    setting_keys = (
        'xray_balancer_mode',
        'xray_balancer_strategy',
        'xray_balancer_auto_group_name',
        'xray_balancer_lte_auto_group_name',
        'xray_balancer_lte_auto_under_host',
        'xray_balancer_lte_triggers',
        'xray_balancer_auto_exclude',
        'xray_balancer_probe_url',
        'xray_balancer_probe_interval',
        'xray_balancer_probe_sampling',
        'xray_balancer_probe_timeout',
        'xray_balancer_tolerance',
        'xray_balancer_tolerance_fallback',
        'xray_balancer_load_expected',
        'xray_balancer_main_lte_baseline_ms',
        'xray_balancer_single_baseline_ms',
        'xray_balancer_lte_baseline_ms',
        'xray_balancer_lte_plus_baseline_ms',
        'xray_balancer_lte_minus_baseline_ms',
        'xray_balancer_dns_servers',
        'xray_balancer_dns_query_strategy',
        'xray_balancer_domain_strategy',
    )
    raw: dict[str, str] = {}
    for key in setting_keys:
        raw[key] = await get_db_setting_async(key, '')
    routing_raw = await get_db_setting_async('xray_balancer_routing_config', '')
    if not str(raw.get('xray_balancer_domain_strategy') or '').strip():
        routing_legacy = parse_routing_config(routing_raw)
        raw['xray_balancer_domain_strategy'] = routing_legacy.domain_strategy
    routing, routing_lte, _ = parse_routing_pair(routing_raw)
    routing.enabled = (await get_db_setting_async('xray_balancer_routing_enabled', '0')) == '1'
    routing_lte.enabled = routing.enabled
    return BalancerOptions(
        node_stats=await _load_node_stats_settings(),
        routing=routing,
        routing_lte=routing_lte,
        balancer=parse_balancer_settings(raw),
    )


async def get_multiple_db_settings_async(keys_with_defaults: dict[str, str]) -> dict[str, str]:
    # 0003: Пакетное чтение нескольких настроек с подстановкой значений по умолчанию
    conn = await _get_db_connection()
    final_settings = keys_with_defaults.copy()
    if not conn: return final_settings
    try:
        placeholders = ','.join('?' for _ in keys_with_defaults)
        query = f"SELECT key, value FROM settings WHERE key IN ({placeholders})"
        async with conn.cursor() as cur:
            await cur.execute(query, list(keys_with_defaults.keys()))
            db_results = await cur.fetchall()
            for key, value in db_results:
                if value: final_settings[key] = value
        return final_settings
    except aiosqlite.Error as e:
        logging.error(f"Database access error while getting multiple settings: {e}")
        return keys_with_defaults
    finally:
        if conn: await conn.close()

def _user_is_blocked(sub_details: dict | None) -> bool:
    if not sub_details:
        return False
    try:
        return int(sub_details.get('is_blocked') or 0) != 0
    except (TypeError, ValueError):
        return bool(sub_details.get('is_blocked'))


_BRN_NODE_UA_RE = re.compile(r'(?i)brn-?node[/ :]+v?(\d+(?:\.\d+){0,3})')
_NAIVE_QUIC_BRN_VERSION = (1, 4, 8)


def _brn_node_version(user_agent: str) -> tuple[int, ...] | None:
    """Версия из User-Agent BRN-Node, например BRN-Node/1.4.8."""
    match = _BRN_NODE_UA_RE.search(user_agent or '')
    if not match:
        return None
    parts = tuple(int(part) for part in match.group(1).split('.') if part.isdigit())
    return parts or None


def _version_at_least(version: tuple[int, ...], target: tuple[int, ...]) -> bool:
    width = max(len(version), len(target))
    left = version + (0,) * (width - len(version))
    right = target + (0,) * (width - len(target))
    return left >= right


def _extra_link_for_client(link: str, user_agent: str) -> bool:
    """naive+quic:// в доп. ссылках — BRN-Node 1.4.8 и новее. Остальное всем."""
    scheme = str(link or '').strip().split(':', 1)[0].lower()
    if scheme != 'naive+quic':
        return True
    version = _brn_node_version(user_agent)
    return version is not None and _version_at_least(version, _NAIVE_QUIC_BRN_VERSION)


def _fill_extra_link(raw: str, client_uuid: str, password_node: str, telegram_id) -> str:
    """Плейсхолдеры доп. ссылки: [UUID], [PASSWORD_NODE], [TGID]."""
    tgid = '' if telegram_id is None else str(telegram_id)
    return (
        str(raw)
        .replace('[UUID]', client_uuid)
        .replace('[PASSWORD_NODE]', password_node or '')
        .replace('[TGID]', tgid)
        .replace('[TelegramID]', tgid)
    )


def _subscription_eligible_for_extra_links(sub_details: dict | None) -> bool:
    """Доп. ссылки (sub_extra_links_active) — только для незаблокированных активных подписок."""
    if not sub_details or _user_is_blocked(sub_details):
        return False
    return sub_details.get('sub_status') == 'Активна'


_USER_TEXT_KEY_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s#]+(?:#.*)?$')


async def _load_user_text_keys(telegram_id) -> list[str]:
    """Ручные URI клиента из user_text_keys. В xray JSON не попадают: их кладём только в links."""
    try:
        tg = int(telegram_id)
    except (TypeError, ValueError):
        return []
    if tg <= 0:
        return []
    conn = await _get_db_connection()
    if not conn:
        return []
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                'SELECT keys_json FROM user_text_keys WHERE telegram_id = ?',
                (tg,),
            )
            row = await cur.fetchone()
    except Exception as e:
        logging.debug(f"[TEXT-KEYS] чтение telegram_id={tg}: {e}")
        return []
    finally:
        await conn.close()
    if not row or not row[0]:
        return []
    try:
        parsed = json.loads(row[0])
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    for item in parsed:
        text = str(item or '').strip()
        if text and _USER_TEXT_KEY_RE.match(text) and text not in out:
            out.append(text)
    return out


async def get_subscription_details_by_uuid_async(uuid: str) -> dict | None:
    # Получение данных подписки по xui_client_uuid или remnawave_short_uuid
    uuid_norm = (uuid or '').strip().lower()
    if not uuid_norm:
        return None
    conn = await _get_db_connection()
    if not conn: return None
    try:
        async with conn.cursor() as cur:
            # Проверяем наличие колонки is_blocked
            await cur.execute("PRAGMA table_info(users)")
            columns = await cur.fetchall()
            column_names = [col[1] for col in columns]
            has_is_blocked = 'is_blocked' in column_names
            has_email = 'email' in column_names
            has_reg_type = 'registration_type' in column_names
            has_created_at = 'created_at' in column_names
            has_total_traffic = 'total_total_bytes' in column_names
            email_col = 'email' if has_email else 'NULL as email'
            reg_col = "COALESCE(registration_type, 'telegram') as registration_type" if has_reg_type else "'telegram' as registration_type"
            created_col = 'created_at' if has_created_at else 'NULL as created_at'
            traffic_col = 'COALESCE(total_total_bytes, 0) as total_total_bytes' if has_total_traffic else '0 as total_total_bytes'
            rmid_col = 'remnawave_user_id' if 'remnawave_user_id' in column_names else 'NULL as remnawave_user_id'
            password_col = 'password_node' if 'password_node' in column_names else 'NULL as password_node'
            uuid_match = (
                "LOWER(COALESCE(xui_client_uuid, '')) = ? "
                "OR LOWER(COALESCE(remnawave_short_uuid, '')) = ?"
            )
            
            if has_is_blocked:
                await cur.execute(
                    f"SELECT username, REDACTED_CONFIG_VALUE_end_date, limit_ip, telegram_id, xui_client_email, "
                    f"remnawave_short_uuid, COALESCE(is_blocked, 0) as is_blocked, {email_col}, {reg_col}, "
                    f"{created_col}, {traffic_col}, {rmid_col}, {password_col} "
                    f"FROM users WHERE {uuid_match} LIMIT 1",
                    (uuid_norm, uuid_norm),
                )
            else:
                await cur.execute(
                    f"SELECT username, REDACTED_CONFIG_VALUE_end_date, limit_ip, telegram_id, xui_client_email, "
                    f"remnawave_short_uuid, 0 as is_blocked, {email_col}, {reg_col}, "
                    f"{created_col}, {traffic_col}, {rmid_col}, {password_col} "
                    f"FROM users WHERE {uuid_match} LIMIT 1",
                    (uuid_norm, uuid_norm),
                )
            
            result = await cur.fetchone()
            if not result: return None
            (
                username, end_date_iso, limit_ip, telegram_id, client_email, remnawave_short_uuid,
                is_blocked, email, registration_type, created_at, total_total_bytes,
                remnawave_user_id, password_node,
            ) = result
            details = {
                "username": username, 
                "telegram_id": telegram_id, 
                "client_email": client_email or "",
                "email": (email or "").strip() if email else "",
                "registration_type": (registration_type or "telegram").strip(),
                "limit_ip": limit_ip,
                "limit_ip_display": str(limit_ip) if limit_ip and limit_ip > 0 else "Без лимита", 
                "end_date_formatted": "Нет данных", 
                "end_date_iso": end_date_iso, 
                "end_date_msk_str": None, 
                "sub_status": None, 
                "time_left_str": None,
                "remnawave_short_uuid": remnawave_short_uuid,
                "is_blocked": bool(int(is_blocked or 0)),
                "created_at": created_at,
                "total_total_bytes": int(total_total_bytes or 0),
                "remnawave_user_id": remnawave_user_id,
                "password_node": (password_node or "").strip(),
            }
            if end_date_iso:
                try:
                    dt_obj = datetime.fromisoformat(end_date_iso)
                    moscow_tz = pytz.timezone('Europe/Moscow')
                    dt_msk = dt_obj.astimezone(moscow_tz) if dt_obj.tzinfo else moscow_tz.localize(dt_obj)
                    now_msk = datetime.now(moscow_tz)
                    details["end_date_formatted"] = dt_msk.strftime('%d.%m.%Y %H:%M')
                    details["end_date_msk_str"] = f"{details['end_date_formatted']} МСК"
                    delta = dt_msk - now_msk
                    if delta.total_seconds() > 0:
                        details["sub_status"] = "Активна"
                        days, rem = divmod(delta.total_seconds(), 86400)
                        hours, rem = divmod(rem, 3600)
                        details["days_left"] = int(days)
                        # Убираем минуты, показываем только дни и часы
                        parts = [f"{int(d)} дн." for d in [days] if d > 0] + [f"{int(h)} ч." for h in [hours] if h > 0]
                        details["time_left_str"] = " ".join(parts) if parts else "меньше часа"
                    else:
                        details["sub_status"] = "Истекла"; details["time_left_str"] = "—"
                        details["days_left"] = 0
                except (ValueError, TypeError):
                    details["end_date_formatted"] = "Ошибка формата даты"
            # Блокировка важнее даты окончания: иначе sub_status остаётся «Активна»
            # и sub_extra_links_active попадают в подписку заблокированного пользователя.
            if details["is_blocked"]:
                details["sub_status"] = "Заблокирована"
                details["days_left"] = 0
                details["time_left_str"] = "—"
            return details
    finally:
        if conn: await conn.close()

async def get_remnawave_subscription_data_async(
    short_uuid: str,
    http_client: httpx.AsyncClient | None = None,
    device_headers: dict | None = None,
) -> dict | None:
    """Получает данные подписки из Remnawave через SDK (с fallback на прямой HTTP-запрос).

    device_headers — X-HWID / X-Device-OS / X-Ver-OS / X-Device-Model / User-Agent на этот запрос.
    На кэшированный SDK их не вешаем: иначе HWID одного клиента утечёт в другие.
    """
    if not short_uuid:
        return None

    remnawave_base_url = await get_db_setting_async('remnawave_base_url')
    if not remnawave_base_url:
        return None

    REMNAWAVE_TIMEOUT = 6.0
    extra = _rw_merge_device_headers({'Accept': 'application/json'}, device_headers)
    # /info устройство не пишет — параллельно бьём в /sub, если sync вкл и есть X-HWID.
    register_task = None
    if device_headers and device_headers.get('X-HWID'):
        register_task = asyncio.create_task(_rw_register_hwid_via_sub(short_uuid, device_headers))

    try:
        sdk = await _remnawave_sdk.get()
        if sdk:
            try:
                if device_headers:
                    resp = await sdk.subscription.client.get(
                        f'/sub/{short_uuid}/info',
                        headers=extra,
                        timeout=REMNAWAVE_TIMEOUT,
                    )
                    if resp.status_code != 200:
                        logging.warning(f"[REMNAWAVE] SDK /info status={resp.status_code}")
                    else:
                        _log_rw_hwid_headers_forwarded('/info', short_uuid, device_headers, resp)
                        parsed = _parse_rw_info_body(resp.text)
                        if parsed:
                            return parsed
                        return None
                else:
                    response = await sdk.subscription.get_subscription_info_by_short_uuid(short_uuid)
                    mapped = _map_rw_sdk_info(response)
                    if mapped:
                        return mapped
                    return None
            except Exception as e:
                _remnawave_sdk.reset()
                logging.warning(f"[REMNAWAVE] SDK ошибка, fallback на HTTP: {type(e).__name__}: {e}")

        try:
            api_url = f"{remnawave_base_url}/api/sub/{short_uuid}/info"
            async with httpx.AsyncClient(timeout=REMNAWAVE_TIMEOUT, verify=False) as client:
                resp = await client.get(api_url, headers=extra)
            if resp.status_code != 200:
                logging.warning(f"[REMNAWAVE] HTTP fallback: status={resp.status_code}")
                return None
            _log_rw_hwid_headers_forwarded('/info', short_uuid, device_headers, resp)
            return _parse_rw_info_body(resp.text)
        except Exception as e:
            logging.error(f"[REMNAWAVE] Исключение (fallback): {type(e).__name__}: {e}", exc_info=True)
            return None
    finally:
        if register_task is not None:
            try:
                await register_task
            except Exception as e:
                logging.warning(f"[REMNAWAVE] HWID sync: /sub task: {type(e).__name__}: {e}")

async def get_user_uuid_by_telegram_id_async(telegram_id: int) -> str | None:
    try:
        conn = await _get_db_connection()
        if not conn:
            return None
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT xui_client_uuid
                    FROM users
                    WHERE telegram_id = ? AND xui_client_uuid IS NOT NULL AND xui_client_uuid != ''
                    ORDER BY (
                        CASE WHEN REDACTED_CONFIG_VALUE_end_date IS NOT NULL AND datetime(REDACTED_CONFIG_VALUE_end_date) > datetime('now', 'utc') THEN 0 ELSE 1 END
                    ), datetime(REDACTED_CONFIG_VALUE_end_date) DESC
                    LIMIT 1
                    """,
                    (int(telegram_id),)
                )
                row = await cur.fetchone()
                return row[0] if row and row[0] else None
        finally:
            await conn.close()
    except Exception as e:
        logging.error(f"get_user_uuid_by_telegram_id_async error: {e}")
        return None

async def check_user_blocked_async(telegram_id: int) -> bool:
    # Проверка блокировки пользователя по telegram_id
    conn = await _get_db_connection()
    if not conn:
        return False
    try:
        async with conn.cursor() as cur:
            # Проверяем наличие колонки is_blocked
            await cur.execute("PRAGMA table_info(users)")
            columns = await cur.fetchall()
            column_names = [col[1] for col in columns]
            has_is_blocked = 'is_blocked' in column_names
            
            if has_is_blocked:
                await cur.execute("SELECT COALESCE(is_blocked, 0) as is_blocked FROM users WHERE telegram_id = ? LIMIT 1", (int(telegram_id),))
            else:
                return False
            
            row = await cur.fetchone()
            if row:
                return bool(row[0])
            return False
    except Exception as e:
        logging.error(f"check_user_blocked_async error: {e}")
        return False
    finally:
        if conn:
            await conn.close()

def is_browser(user_agent: str) -> bool:
    ua = (user_agent or '').lower()
    if 'titan' in ua or 'tutnet' in ua:
        return False
    return any(b in (user_agent or '') for b in ['Mozilla', 'Chrome', 'Safari', 'Firefox', 'Opera', 'Edge'])

_LOCAL_IPS = frozenset({'REDACTED_CONFIG_VALUE', '::1', 'localhost', '0.0.0.0'})
_INTERNAL_UA_PREFIXES = ('python-httpx/', 'python-requests/', 'curl/', 'wget/')


def _is_internal_request(ip_address: str, user_agent: str) -> bool:
    """Возвращает True для внутренних/локальных запросов, которые не нужно логировать."""
    if ip_address and ip_address.split(':')[0] in _LOCAL_IPS:
        return True
    if user_agent:
        ua = user_agent.lower()
        for prefix in _INTERNAL_UA_PREFIXES:
            if ua.startswith(prefix.lower()):
                return True
    return False


async def _log_device_access(
    uuid: str,
    ip_address: str,
    hwid: str,
    os: str,
    os_version: str,
    model: str,
    user_agent: str,
    status_code: int,
    response_size: int
):
    """Асинхронная запись данных устройства в devices.db"""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return

    hwid = _plain_device_header(hwid, hwid=True)
    os = _plain_device_header(os, limit=64)
    os_version = _plain_device_header(os_version, limit=64)
    model = _plain_device_header(model, limit=128)
    user_agent = _plain_device_header(user_agent, limit=512)
    ip_address = _plain_device_header(ip_address, limit=64) or 'unknown'

    if _is_internal_request(ip_address, user_agent):
        logging.debug(f"[devices] Пропуск внутреннего запроса для {uuid}: ip={ip_address}, ua={user_agent[:40] if user_agent else ''}")
        return

    try:
        access_time = datetime.utcnow().isoformat()
        happ_ios_rebind = (await get_db_setting_async('happ_ios_hwid_rebind_enabled', '0')) == '1'
        # Новое устройство — сразу в Remnawave Admin, пока оно не записано и ещё «незнакомое»
        await admin_devices.notify_if_new(
            uuid, hwid, os=os, os_version=os_version, model=model, user_agent=user_agent,
        )

        await insert_access_record(
            uuid=uuid,
            ip_address=ip_address,
            hwid=hwid or '',
            os=os or '',
            os_version=os_version or '',
            model=model or '',
            user_agent=user_agent or '',
            access_time=access_time,
            method='GET',
            path=f'/api/sub/{uuid}',
            status_code=status_code,
            response_size=response_size,
            happ_ios_rebind=happ_ios_rebind,
        )
        logging.debug(f"Записано устройство для {uuid}: HWID={hwid[:20] if hwid else 'N/A'}..., OS={os}, IP={ip_address}")
    except Exception as e:
        # Логируем ошибку, но не прерываем выполнение
        logging.debug(f"Ошибка записи устройства для {uuid}: {e}")

async def build_user_info_header_from_db(sub_details: dict | None, http_client: httpx.AsyncClient | None = None, remnawave_data: dict | None = None, device_headers: dict | None = None) -> str | None:
    # 0013a: Формирование заголовка Subscription-Userinfo из данных БД
    # remnawave_data — если уже получен выше (параллельный gather), не делать повторный запрос к API
    if not sub_details:
        return None
    
    end_date_iso = sub_details.get('end_date_iso')
    if not end_date_iso:
        return None
    
    try:
        dt_obj = datetime.fromisoformat(end_date_iso)
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
        expire_timestamp = int(dt_obj.timestamp())
        
        upload_bytes = 0
        download_bytes = 0
        total_bytes = 0
        
        remnawave_short_uuid = sub_details.get('remnawave_short_uuid')
        
        if remnawave_short_uuid:
            if not remnawave_data:
                remnawave_data = await get_remnawave_subscription_data_async(
                    remnawave_short_uuid, http_client, device_headers=device_headers,
                )
            if remnawave_data and remnawave_data.get('isFound') and remnawave_data.get('user'):
                user_data = remnawave_data['user']
                try:
                    # Получаем данные о трафике из Remnawave
                    traffic_used_bytes = user_data.get('trafficUsedBytes', 0)
                    traffic_limit_bytes = user_data.get('trafficLimitBytes', 0)
                    
                    # Преобразуем в int
                    traffic_used_bytes = int(traffic_used_bytes) if traffic_used_bytes else 0
                    traffic_limit_bytes = int(traffic_limit_bytes) if traffic_limit_bytes else 0
                    
                    # В Remnawave обычно не разделяют upload/download, используем общий used
                    # Для совместимости с форматом Subscription-Userinfo распределяем поровну
                    if traffic_used_bytes > 0:
                        upload_bytes = traffic_used_bytes // 2
                        download_bytes = traffic_used_bytes // 2
                    
                    # total_bytes: если есть лимит - используем его, иначе 0 (бесконечный)
                    total_bytes = traffic_limit_bytes if traffic_limit_bytes > 0 else 0
                    
                    logging.debug(f"[SUBSCRIPTION-USERINFO] Remnawave трафик: used={traffic_used_bytes}, limit={traffic_limit_bytes}, upload={upload_bytes}, download={download_bytes}, total={total_bytes}")
                except (ValueError, TypeError, AttributeError) as e:
                    logging.warning(f"[SUBSCRIPTION-USERINFO] Ошибка получения трафика из Remnawave: {e}, используем 0")
                    upload_bytes = 0
                    download_bytes = 0
                    total_bytes = 0
        
        # Если Remnawave не вернул данные — используем 0 (бесконечный трафик)
        # Формируем заголовок: upload=bytes; download=bytes; total=bytes; expire=timestamp
        # total=0 означает бесконечный трафик
        header = f"upload={upload_bytes}; download={download_bytes}; total={total_bytes}; expire={expire_timestamp}"
        return header
    except (ValueError, TypeError, AttributeError) as e:
        logging.debug(f"Ошибка формирования Subscription-Userinfo из БД: {e}")
        return None
async def _get_db_rw_connection():
    """
    Подключение к БД для записи.
    Устанавливает WAL режим и настройки для безопасной параллельной работы с ботом и веб-админкой.
    КРИТИЧЕСКИ ВАЖНО: Всегда устанавливаем WAL, чтобы не перезаписывать журналы, созданные другими процессами.
    """
    try:
        conn = await aiosqlite.connect(DATABASE_NAME, timeout=30)
        # КРИТИЧЕСКИ ВАЖНО: Всегда устанавливаем WAL для безопасной параллельной работы
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=30000;")  # Унифицированный таймаут 30 сек
        await conn.execute("PRAGMA foreign_keys=ON;")
        return conn
    except aiosqlite.Error as e:
        logging.error(f"Failed to open RW database: {e}")
        return None


async def _local_only(request: Request):
    """Dependency: разрешает запрос только с localhost."""
    host = request.client.host if request.client else None
    if host not in ('REDACTED_CONFIG_VALUE', '::1', 'localhost'):
        raise HTTPException(status_code=403, detail="Local access only")


def _format_device_rows(rows, *, classify_app: bool = True) -> list:
    try:
        from xuiweb.api.device_fetch import format_device_rows
    except ImportError:
        from api.device_fetch import format_device_rows  # type: ignore[no-redef]
    return format_device_rows(rows, classify_app=classify_app)


async def _fetch_devices_by_uuid(uuid: str, *, hwid_only: bool) -> JSONResponse:
    try:
        from xuiweb.api.device_fetch import fetch_devices_payload
    except ImportError:
        from api.device_fetch import fetch_devices_payload  # type: ignore[no-redef]
    body, status = await fetch_devices_payload(uuid, hwid_only=hwid_only)
    return JSONResponse(body, status_code=status)


async def _fetch_devices_amount(uuids: str) -> JSONResponse:
    try:
        from xuiweb.api.device_fetch import fetch_devices_amount_payload
    except ImportError:
        from api.device_fetch import fetch_devices_amount_payload  # type: ignore[no-redef]
    body, status = await fetch_devices_amount_payload(uuids)
    return JSONResponse(body, status_code=status)


async def _fetch_devices_preview(uuids: str) -> JSONResponse:
    try:
        from xuiweb.api.device_fetch import fetch_devices_preview_payload
    except ImportError:
        from api.device_fetch import fetch_devices_preview_payload  # type: ignore[no-redef]
    body, status = await fetch_devices_preview_payload(uuids)
    return JSONResponse(body, status_code=status)


@app.get("/devices/preview/{uuids}", response_class=JSONResponse)
async def get_devices_preview_endpoint(uuids: str, _: None = Depends(_local_only)):
    """
    Устройства по нескольким uuid в том же формате, что GET /devices/{uuid}
    (модель через prettify_device_model).

    До 15 uuid через запятую: ``/devices/preview/uuid1,uuid2``
    Только localhost.
    """
    return await _fetch_devices_preview(uuids)


@app.get("/devices/amount/{uuids}", response_class=JSONResponse)
async def get_devices_amount_endpoint(uuids: str, _: None = Depends(_local_only)):
    """
    Количество подключённых устройств (только с HWID) по одному или нескольким uuid.

    До 15 uuid через запятую: ``/devices/amount/uuid1,uuid2,uuid3``
    Только для запросов с localhost.
    """
    return await _fetch_devices_amount(uuids)


@app.get("/devices/{uuid}/all", response_class=JSONResponse)
async def get_all_devices_by_uuid_endpoint(uuid: str, _: None = Depends(_local_only)):
    """
    Все записи REDACTED_CONFIG_VALUE_access для uuid — с HWID и без.
    Только для запросов с localhost.
    """
    return await _fetch_devices_by_uuid(uuid, hwid_only=False)


@app.get("/devices/{uuid}", response_class=JSONResponse)
async def get_devices_by_uuid_endpoint(uuid: str, _: None = Depends(_local_only)):
    """
    Возвращает устройства пользователя по UUID.
    Только для запросов с localhost.
    Возвращает только записи с HWID (пустые — исключаются).
    """
    return await _fetch_devices_by_uuid(uuid, hwid_only=True)


@app.get("/devices/{uuid}/trash", response_class=JSONResponse)
async def get_device_trash_endpoint(uuid: str, _: None = Depends(_local_only)):
    """Корзина устройств подписки (удалённые клиентом uuid+hwid)."""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"error": "devices module not available"}, status_code=503)
    from devices.database import list_trash
    items = await list_trash(uuid)
    return JSONResponse({"ok": True, "uuid": uuid, "count": len(items), "devices": items})


@app.get("/devices/{uuid}/trash/{hwid}", response_class=JSONResponse)
async def check_device_trash_endpoint(uuid: str, hwid: str, _: None = Depends(_local_only)):
    """Быстрая проверка для subpage: лежит ли (uuid, hwid) в корзине (чтобы не отдавать кэш)."""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"trashed": False})
    from devices.database import is_device_trashed
    return JSONResponse({"trashed": await is_device_trashed(uuid, hwid)})


@app.delete("/devices/{uuid}/trash", response_class=JSONResponse)
async def clear_device_trash_endpoint(uuid: str, _: None = Depends(_local_only)):
    """Очистить корзину целиком — все устройства снова смогут подключиться."""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"error": "devices module not available"}, status_code=503)
    from devices.database import clear_trash
    n = await clear_trash(uuid)
    logging.info(f"[devices] Корзина очищена uuid={uuid}: {n}")
    _subpage_cache_invalidate(uuid)
    return JSONResponse({"ok": True, "removed": n})


@app.delete("/devices/{uuid}/trash/{hwid}", response_class=JSONResponse)
async def restore_device_from_trash_endpoint(uuid: str, hwid: str, _: None = Depends(_local_only)):
    """Убрать одно устройство из корзины (восстановить)."""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"error": "devices module not available"}, status_code=503)
    if not hwid or len(hwid) < 4 or len(hwid) > 128:
        return JSONResponse({"ok": False, "error": "Invalid hwid"}, status_code=400)
    from devices.database import restore_from_trash
    if not await restore_from_trash(uuid, hwid):
        return JSONResponse({"ok": False, "error": "Not in trash"}, status_code=404)
    logging.info(f"[devices] Восстановлено из корзины hwid={hwid[:20]}... uuid={uuid}")
    _subpage_cache_invalidate(uuid)
    return JSONResponse({"ok": True})


@app.delete("/devices/{uuid}/{hwid}", response_class=JSONResponse)
async def delete_device_endpoint(
    uuid: str, hwid: str, trash: int = 1, by: str = 'client', _: None = Depends(_local_only),
):
    """
    Удаляет одно устройство (по hwid) пользователя (по uuid) из REDACTED_CONFIG_VALUE_access.
    Тот же HWID снимается в Remnawave, если панель доступна.
    Массовая очистка devices.db сюда не ходит. Только localhost.
    """
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"error": "devices module not available"}, status_code=503)

    if not hwid or len(hwid) < 4 or len(hwid) > 128:
        return JSONResponse({"ok": False, "error": "Invalid hwid"}, status_code=400)

    try:
        from devices.database import get_db_connection
        async with get_db_connection(read_only=False) as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND hwid = ?",
                (uuid, hwid)
            )
            row = await cursor.fetchone()
            if not row or row[0] == 0:
                return JSONResponse({"ok": False, "error": "Device not found"}, status_code=404)

            if not trash:
                await db.execute(
                    "DELETE FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND hwid = ?",
                    (uuid, hwid)
                )
                await db.commit()

        if trash:
            from devices.database import move_device_to_trash
            await move_device_to_trash(uuid, hwid, deleted_by=(by or 'client')[:16])
        _subpage_cache_invalidate(uuid)
        logging.info(
            f"[devices] Удалено устройство HWID={hwid[:20]}... для uuid={uuid} trash={bool(trash)}"
        )
        try:
            await _delete_hwid_from_remnawave(uuid, hwid, force=bool(trash))
        except Exception as e:
            logging.warning(f"[devices] Ошибка синхронизации удаления HWID с Remnawave: {e}")
        return JSONResponse({"ok": True})
    except Exception as e:
        logging.error(f"[devices] Ошибка удаления устройства для {uuid}: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/devices/{uuid}/{hwid}/name", response_class=JSONResponse)
async def set_device_name_endpoint(uuid: str, hwid: str, request: Request, _: None = Depends(_local_only)):
    """
    Задаёт пользовательское имя устройства (uuid+hwid).
    Только для запросов с localhost. Имя санитизируется и режется до 15 символов.
    Тело: JSON {"custom_name": "..."}.
    """
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"error": "devices module not available"}, status_code=503)

    if not hwid or len(hwid) < 4 or len(hwid) > 128:
        return JSONResponse({"ok": False, "error": "Invalid hwid"}, status_code=400)

    try:
        body = await request.body()
        try:
            data = json.loads(body) if body else {}
        except Exception:
            data = {}
        raw_name = data.get('custom_name', '') if isinstance(data, dict) else ''

        from devices.database import set_device_custom_name, sanitize_device_name
        ok = await set_device_custom_name(uuid, hwid, raw_name)
        if not ok:
            return JSONResponse({"ok": False, "error": "Device not found"}, status_code=404)
        return JSONResponse({"ok": True, "custom_name": sanitize_device_name(raw_name)})
    except Exception as e:
        logging.error(f"[devices] Ошибка задания имени устройства для {uuid}: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ── Кастомные тексты заглушек подписки (BLOCKED / DEVICE_LIMIT / EXPIRED) ─
# Хранятся в общем JSON settings.subpage_config (ключ stubs.*),
# редактируются в /settings/subpage. HWID/UA обрабатывает subpage;
# эти заглушки отдаёт xuiweb в JSON подписки — массивом links.
#
# Поведение BLOCKED / DEVICE_LIMIT:
#   • если список пуст → дефолтные фразы;
#   • каждая фраза → отдельная vless-заглушка (#fragment = текст).
#
# EXPIRED: то же + смешанный ввод — строка может быть полным URI подписки
# (REDACTED_SUBSCRIPTION_URI REDACTED_SUBSCRIPTION_URI REDACTED_SUBSCRIPTION_URI REDACTED_SUBSCRIPTION_URI REDACTED_SUBSCRIPTION_URI hy2://, REDACTED_SUBSCRIPTION_URI тогда
# она попадает в links без изменений, но только 3 дня после даты окончания.
# Дальше готовые ссылки убираются, остаются текстовые заглушки.
_DEFAULT_STUBS_BLOCKED      = ['Вы были заблокированы']
_DEFAULT_STUBS_DEVICE_LIMIT = [
    '🇦🇱 Превышен лимит устройств',
    '🇦🇱 Увеличьте или удалите',
    '🇦🇱 Лишние уст-ва в боте',
]
_DEFAULT_STUBS_EXPIRED      = ['Подписка истекла']
_DEFAULT_STUBS_HWID_BLOCKED = [
    'Данное устройство ограничено',
    'Обратитесь в поддержку',
]

_DEFAULT_STUBS_DEVICE_TRASHED = [
    '🚫 Устройство недоступно',
    '♻️ Восстановите его в боте',
    '📱 Мои устройства',
    '🗑 Корзина',
    '🔑 HWID: {hwid}',
]

_STUB_REASON_DEFAULTS: dict[str, list[str]] = {
    'DEVICE_TRASHED': _DEFAULT_STUBS_DEVICE_TRASHED,
    'BLOCKED': _DEFAULT_STUBS_BLOCKED,
    'DEVICE_LIMIT': _DEFAULT_STUBS_DEVICE_LIMIT,
    'EXPIRED': _DEFAULT_STUBS_EXPIRED,
    'HWID_BLOCKED': _DEFAULT_STUBS_HWID_BLOCKED,
}


async def _get_xuiweb_stub_texts(reason: str) -> list[str]:
    """Список строк заглушек из админки. reason ∈ BLOCKED | DEVICE_LIMIT | EXPIRED | HWID_BLOCKED | DEVICE_TRASHED."""
    defaults = _STUB_REASON_DEFAULTS.get(reason) or _DEFAULT_STUBS_DEVICE_LIMIT
    raw = await get_db_setting_async('subpage_config', '')
    if not raw:
        return defaults
    try:
        cfg = json.loads(raw) or {}
    except (ValueError, TypeError):
        return defaults
    custom = (cfg.get('stubs') or {}).get(reason) or []
    if not isinstance(custom, list):
        return defaults
    cleaned = [str(x).strip() for x in custom if str(x).strip()]
    return cleaned or defaults


_EXPIRED_READY_LINK_DAYS = 3


def _expired_ready_links_visible(end_date_iso: str | None) -> bool:
    """Готовые URI в заглушке EXPIRED видны только 3 суток после окончания подписки."""
    if not end_date_iso:
        return False
    try:
        dt_obj = datetime.fromisoformat(str(end_date_iso))
    except (ValueError, TypeError):
        return False
    moscow_tz = pytz.timezone('Europe/Moscow')
    end_msk = dt_obj.astimezone(moscow_tz) if dt_obj.tzinfo else moscow_tz.localize(dt_obj)
    now_msk = datetime.now(moscow_tz)
    return now_msk < end_msk + timedelta(days=_EXPIRED_READY_LINK_DAYS)


def _is_ready_made_subscription_uri(s: str) -> bool:
    low = (s or '').lstrip().lower()
    return any(
        low.startswith(p)
        for p in (
            'vless://',
            'vmess://',
            'trojan://',
            'ss://',
            'hysteria2://',
            'hy2://',
            'tuic://',
        )
    )


def _mixed_stub_entries_to_links(entries: list[str]) -> list[str]:
    """Текст → vless-заглушка с #fragment; готовый URI → как есть (до 10 шт.)."""
    from urllib.parse import quote as _q

    out: list[str] = []
    gen_i = 0
    for raw in entries[:10]:
        s = (raw or '').strip()
        if not s:
            continue
        if _is_ready_made_subscription_uri(s):
            out.append(s)
            continue
        i = gen_i % 10
        gen_i += 1
        out.append(
            f"REDACTED_SUBSCRIPTION_URI{i}-0000-0000-0000-00000000000{i}@192.0.2.1:1"
            f"?security=none&type=tcp#{_q(s)}"
        )
    return out


def _build_stub_links(labels: list[str]) -> list[str]:
    """Только текстовые метки → vless-заглушки (совместимость с BLOCKED / DEVICE_LIMIT)."""
    return _mixed_stub_entries_to_links(labels)


def _hwid_limit_enforced(
    hwid_limit_enabled: str,
    limit_ip: int,
    device_hwid: str,
    device_user_agent: str,
) -> bool:
    """Лимит по HWID: VPN-клиент с переданным X-HWID и включённой настройкой."""
    return (
        SUBSCRIPTION_LOG_AVAILABLE
        and hwid_limit_enabled == '1'
        and limit_ip > 0
        and bool(device_hwid)
        and not is_browser(device_user_agent or '')
    )


async def _subscription_page_url(uuid: str) -> str:
    connect_url = await get_db_setting_async('sub_page_url', 'https://vpn.example.com')
    return f"{connect_url.rstrip('/')}/sub/{uuid}"


def _format_reg_type_label(sub_details: dict) -> str:
    """SITE — регистрация через сайт, TG — через Telegram (бот)."""
    v = str(sub_details.get('registration_type') or '').strip().lower()
    return 'SITE' if v == 'site' else 'TG'


def _format_rmid(sub_details: dict) -> str:
    """Числовой users.remnawave_user_id для плейсхолдера [RMID]. Пусто, если id нет."""
    raw = sub_details.get('remnawave_user_id')
    if raw is None or str(raw).strip() == '':
        return ''
    try:
        return str(int(raw))
    except (TypeError, ValueError):
        return ''


def _api_user_identity(sub_details: dict) -> dict:
    """telegramId, email, regType и rmid (users.remnawave_user_id) для API подписки."""
    tid = sub_details.get('telegram_id')
    try:
        telegram_id = int(tid) if tid is not None else 0
    except (ValueError, TypeError):
        telegram_id = 0
    return {
        'telegramId': telegram_id,
        'email': str(sub_details.get('email') or '').strip(),
        'regType': _format_reg_type_label(sub_details),
        'rmid': _format_rmid(sub_details),
    }


async def _api_user_fields(sub_details: dict, uuid: str) -> dict:
    """Идентичность пользователя + magicToken для плейсхолдера [MagicToken] в subpage."""
    fields = _api_user_identity(sub_details)
    if _user_is_blocked(sub_details):
        return fields
    telegram_id = fields.get('telegramId') or 0
    if not telegram_id:
        return fields
    try:
        token = await mint_or_refresh_subscription_portal_token(telegram_id, uuid)
        if token:
            fields['magicToken'] = token
    except Exception as e:
        logging.warning(f'[MagicToken] mint failed for {uuid}: {e}')
    return fields


async def _build_alkatras_response_dict(uuid: str, sub_details: dict, stub_lines: list[str]) -> dict:
    """Заглушка «Тех работы» для пользователей, не прошедших фильтр Алькатрас."""
    subscription_url = await _subscription_page_url(uuid)
    stub_links = _build_stub_links(stub_lines)
    user_fields = await _api_user_fields(sub_details, uuid)
    return {
        "isFound": True,
        "user": {
            "shortUuid": uuid,
            "daysLeft": 0,
            "trafficUsed": "0",
            "trafficLimit": "0",
            "lifetimeTrafficUsed": "0",
            "lifetimeTrafficUsedBytes": "0",
            "trafficLimitBytes": "0",
            "trafficUsedBytes": "0",
            "username": sub_details.get('username', ''),
            "expiresAt": "",
            "isActive": False,
            "userStatus": "MAINTENANCE",
            "trafficLimitStrategy": "NO_RESET",
            **user_fields,
        },
        "links": stub_links,
        "ssConfLinks": {},
        "REDACTED_CONFIG_VALUEUrl": subscription_url,
    }


async def _alkatras_should_block(uuid: str, sub_details: dict) -> tuple[bool, dict | None]:
    """Проверка Алькатрас. Возвращает (blocked, response_dict)."""
    cfg = await load_alkatras_settings(get_db_setting_async)
    if not cfg.get('enabled'):
        return False, None
    ok, reasons = await check_alkatras_eligibility(
        cfg=cfg,
        sub_details=sub_details,
        count_payments=lambda tid: count_successful_payments_async(tid, _get_db_connection),
    )
    if ok:
        return False, None
    logging.info(
        '[Alkatras] stub for uuid=%s tg=%s reasons=%s',
        uuid,
        sub_details.get('telegram_id'),
        ','.join(reasons),
    )
    return True, await _build_alkatras_response_dict(uuid, sub_details, cfg['stub_lines'])


async def _trial_hwid_abuse_should_block(
    uuid: str,
    sub_details: dict,
    device_hwid: str,
    device_user_agent: str,
) -> tuple[bool, dict | None]:
    """Абуз триала по HWID. Возвращает (blocked, response_dict). Без записи в blocklist."""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return False, None
    if not _hwid_blocklist_enforced(device_hwid, device_user_agent):
        return False, None
    try:
        blocked = await should_block_trial_hwid_abuse(
            uuid=uuid,
            hwid=device_hwid,
            sub_details=sub_details,
            get_bot_db=_get_db_connection,
        )
    except Exception as e:
        logging.warning('[trial-hwid-abuse] check failed for %s: %s', uuid, e)
        return False, None
    if not blocked:
        return False, None
    return True, await _build_hwid_blocked_response_dict(uuid, sub_details)


async def _admin_stub_reason(
    uuid: str,
    sub_details: dict,
    device_hwid: str,
    device_user_agent: str,
    http_client,
) -> str | None:
    """Вердикт Remnawave Admin: 'hwid_blacklist' / 'trial_abuse' или None (ключи)."""
    if not _hwid_blocklist_enforced(device_hwid, device_user_agent):
        return None
    telegram_id = sub_details.get('telegram_id')
    paid = False
    if telegram_id:
        try:
            paid = await count_successful_payments_async(telegram_id, _get_db_connection) > 0
        except Exception as e:
            logging.warning('[admin-gate] оплаты %s: %s', telegram_id, e)
    return await admin_gate.stub_reason(
        uuid=uuid,
        hwid=device_hwid,
        telegram_id=telegram_id,
        created_at=sub_details.get('created_at'),
        paid=paid,
        http_client=http_client,
    )


async def _build_hwid_blocked_response_dict(
    uuid: str, sub_details: dict, *, reason: str = 'HWID_BLOCKED', user_status: str = 'HWID_BLOCKED',
    hwid: str = '',
) -> dict:
    """Заглушки для HWID из глобального blocklist (или корзины устройств — reason=DEVICE_TRASHED)."""
    subscription_url = await _subscription_page_url(uuid)
    stub_labels = await _get_xuiweb_stub_texts(reason)
    # {hwid} → HWID запросившего устройства, целиком (он ≤128 символов, во fragment ссылки лимита нет).
    _hw = (hwid or '').strip() or '—'
    stub_labels = [str(x).replace('{hwid}', _hw) for x in stub_labels]
    stub_links = _build_stub_links(stub_labels)

    is_active = sub_details.get('sub_status') == 'Активна'
    days_left = sub_details.get('days_left', 0)
    user_fields = await _api_user_fields(sub_details, uuid)
    return {
        "isFound": True,
        "user": {
            "shortUuid": uuid,
            "daysLeft": days_left,
            "trafficUsed": "0",
            "trafficLimit": "0",
            "lifetimeTrafficUsed": "0",
            "lifetimeTrafficUsedBytes": "0",
            "trafficLimitBytes": "0",
            "trafficUsedBytes": "0",
            "username": sub_details.get('username', ''),
            "expiresAt": "",
            "isActive": is_active,
            "userStatus": user_status,
            "trafficLimitStrategy": "NO_RESET",
            "limitIp": sub_details.get('limit_ip') or 0,
            **user_fields,
        },
        "links": stub_links,
        "ssConfLinks": {},
        "REDACTED_CONFIG_VALUEUrl": subscription_url,
    }


def _subpage_cache_invalidate(uuid: str) -> None:
    """Сброс кэша ответов subpage для uuid (fire-and-forget), если задан SUBPAGE_CACHE_PURGE_URL."""
    url = (os.getenv('SUBPAGE_CACHE_PURGE_URL') or '').strip()
    if not url or not uuid:
        return

    async def _go():
        try:
            async with httpx.AsyncClient(timeout=3) as cl:
                await cl.post(url.replace('{uuid}', uuid))
        except Exception as e:
            logging.debug(f"[subpage] cache purge {uuid}: {e}")

    try:
        asyncio.get_running_loop().create_task(_go())
    except RuntimeError:
        pass


async def _device_trashed(uuid: str, device_hwid: str, device_user_agent: str) -> bool:
    """(uuid, hwid) лежит в корзине устройств → подписку не отдаём, устройство не регистрируем."""
    if not SUBSCRIPTION_LOG_AVAILABLE or not device_hwid or is_browser(device_user_agent or ''):
        return False
    try:
        from devices.database import is_device_trashed, touch_trash_hit
        if await is_device_trashed(uuid, device_hwid):
            asyncio.create_task(touch_trash_hit(uuid, device_hwid))
            return True
    except Exception as e:
        logging.warning(f"[TRASH] check failed for {uuid}: {e}")
    return False


def _hwid_blocklist_enforced(device_hwid: str, device_user_agent: str) -> bool:
    return bool(device_hwid) and not is_browser(device_user_agent or '')


async def _build_device_limit_response_dict(
    uuid: str,
    sub_details: dict,
    http_client: httpx.AsyncClient | None = None,
) -> dict:
    subscription_url = await _subscription_page_url(uuid)
    stub_labels = await _get_xuiweb_stub_texts('DEVICE_LIMIT')
    stub_links = _build_stub_links(stub_labels)

    is_active = sub_details.get('sub_status') == 'Активна'
    days_left = sub_details.get('days_left', 0)

    expires_at_str = ''
    end_iso = sub_details.get('end_date_iso')
    if end_iso:
        try:
            dt_e = datetime.fromisoformat(end_iso)
            if dt_e.tzinfo is None:
                dt_e = dt_e.replace(tzinfo=timezone.utc)
            expires_at_str = dt_e.isoformat()
        except (ValueError, TypeError):
            expires_at_str = ''

    traffic_used_bytes = 0
    traffic_limit_bytes = 0
    traffic_used_str = '0'
    traffic_limit_str = '0'

    if sub_details.get('remnawave_short_uuid'):
        # Устройство сверх лимита в бот не пишется — HWID в панель тоже не передаём,
        # иначе GET /sub зарегистрирует его в Remnawave.
        remnawave_data = await get_remnawave_subscription_data_async(
            sub_details['remnawave_short_uuid'], http_client,
        )
        if remnawave_data and remnawave_data.get('user'):
            user_data = remnawave_data['user']
            traffic_used_bytes = user_data.get('trafficUsedBytes', 0)
            traffic_limit_bytes = user_data.get('trafficLimitBytes', 0)
            try:
                traffic_used_bytes = int(traffic_used_bytes) if traffic_used_bytes else 0
                traffic_limit_bytes = int(traffic_limit_bytes) if traffic_limit_bytes else 0
            except (ValueError, TypeError):
                traffic_used_bytes = 0
                traffic_limit_bytes = 0
            if traffic_limit_bytes > 0:
                traffic_used_gb = traffic_used_bytes / (1024 ** 3)
                traffic_limit_gb = traffic_limit_bytes / (1024 ** 3)
                traffic_used_str = f'{traffic_used_gb:.2f} GiB'
                traffic_limit_str = f'{traffic_limit_gb:.2f} GiB'
            else:
                traffic_limit_str = 'Unlimited'

    limit_ip = sub_details.get('limit_ip')
    limit_ip_display = str(limit_ip) if limit_ip and limit_ip > 0 else 'Без лимита'

    user_fields = await _api_user_fields(sub_details, uuid)
    return {
        "isFound": True,
        "user": {
            "shortUuid": uuid,
            "daysLeft": days_left,
            "trafficUsed": traffic_used_str,
            "trafficLimit": traffic_limit_str,
            "lifetimeTrafficUsed": traffic_used_str,
            "lifetimeTrafficUsedBytes": str(traffic_used_bytes),
            "trafficLimitBytes": str(traffic_limit_bytes) if traffic_limit_bytes > 0 else "0",
            "trafficUsedBytes": str(traffic_used_bytes),
            "username": sub_details.get('username', ''),
            "expiresAt": expires_at_str,
            "isActive": is_active,
            "userStatus": "DEVICE_LIMIT",
            "trafficLimitStrategy": "NO_RESET",
            "limitIp": limit_ip or 0,
            "limitIpDisplay": limit_ip_display,
            **user_fields,
        },
        "links": stub_links,
        "ssConfLinks": {},
        "REDACTED_CONFIG_VALUEUrl": subscription_url,
    }


async def _tgfree_links(sub_details: dict) -> list[str]:
    """Telegram Free: личные ссылки на отдельную ноду — только для истёкших, в окне дней и в пределах лимита.

    UUID клиенту выдаёт синхронизация админки, когда добавляет его на ноду; без UUID ссылки нет.
    """
    try:
        import tgfree_rules as tgr

        if await get_db_setting_async(tgr.SETTING_ENABLED, '0') != '1':
            return []
        tid = sub_details.get('telegram_id')
        end_raw = sub_details.get('end_date_iso')
        days = tgr.parse_days(await get_db_setting_async(tgr.SETTING_DAYS, str(tgr.DEFAULT_DAYS)))
        if tid is None or not tgr.in_expired_window(tgr.parse_end(end_raw), days):
            return []
        data = json.loads(await get_db_setting_async(tgr.SETTING_LINKS, '') or '{}')
        templates = [
            item['uri'] for item in (data.get('links') or [])
            if isinstance(item, dict) and isinstance(item.get('uri'), str) and '{uuid}' in item['uri']
        ]
        if not templates:
            return []
        conn = await _get_db_connection()
        if not conn:
            return []
        try:
            async with conn.execute(
                'SELECT tgfree_uuid, tgfree_used_bytes, tgfree_limit_bytes, tgfree_period FROM users WHERE telegram_id = ?',
                (tid,),
            ) as cur:
                row = await cur.fetchone()
        except aiosqlite.OperationalError:
            return []
        finally:
            await conn.close()
        if not row or not row[0]:
            return []
        node_uuid, used, limit, period = row
        global_limit = tgr.parse_traffic_bytes(
            await get_db_setting_async(tgr.SETTING_TRAFFIC_GB, str(tgr.DEFAULT_TRAFFIC_GB))
        )
        if not tgr.same_period(period, end_raw):
            used, limit = 0, None
        limit = tgr.effective_limit(limit, global_limit)
        if not tgr.has_traffic_left(used, limit):
            return []
        label = tgr.usage_label(used, limit)
        return [tgr.with_remark_suffix(t.replace('{uuid}', str(node_uuid)), label) for t in templates]
    except Exception as e:
        logging.warning('[TGFREE] ссылки не собраны: %s: %s', type(e).__name__, e)
        return []


async def _build_expired_response_dict(uuid: str, sub_details: dict) -> dict:
    exp_entries = await _get_xuiweb_stub_texts('EXPIRED')
    if not _expired_ready_links_visible(sub_details.get('end_date_iso')):
        ready_count = sum(1 for item in exp_entries if _is_ready_made_subscription_uri(item))
        exp_entries = [item for item in exp_entries if not _is_ready_made_subscription_uri(item)]
        if ready_count:
            logging.info(
                '[API/sub] EXPIRED: готовые ссылки скрыты через %s дн. после окончания, uuid=%s, убрано=%s',
                _EXPIRED_READY_LINK_DAYS, uuid, ready_count,
            )
    exp_links = _mixed_stub_entries_to_links(exp_entries)
    if not exp_links:
        exp_links = _mixed_stub_entries_to_links(_DEFAULT_STUBS_EXPIRED)
    exp_links = await _tgfree_links(sub_details) + exp_links

    expires_at_str = ''
    end_iso = sub_details.get('end_date_iso')
    if end_iso:
        try:
            dt_e = datetime.fromisoformat(end_iso)
            if dt_e.tzinfo is None:
                dt_e = dt_e.replace(tzinfo=timezone.utc)
            expires_at_str = dt_e.isoformat()
        except (ValueError, TypeError):
            expires_at_str = ''

    user_fields = await _api_user_fields(sub_details, uuid)
    return {
        'isFound': True,
        'user': {
            'shortUuid': uuid,
            'daysLeft': 0,
            'trafficUsed': '0',
            'trafficLimit': '0',
            'lifetimeTrafficUsed': '0',
            'lifetimeTrafficUsedBytes': '0',
            'trafficLimitBytes': '0',
            'trafficUsedBytes': '0',
            'username': sub_details.get('username', ''),
            'expiresAt': expires_at_str,
            'isActive': False,
            'userStatus': 'EXPIRED',
            'trafficLimitStrategy': 'NO_RESET',
            **user_fields,
        },
        'links': exp_links,
        'ssConfLinks': {},
        'REDACTED_CONFIG_VALUEUrl': await _subscription_page_url(uuid),
    }


def _schedule_device_access_log(
    uuid: str,
    request: Request,
    client_ip: str,
    device_hwid: str,
    device_user_agent: str,
    response_payload: dict,
) -> None:
    """Fire-and-forget запись устройства (вызывать только если HWID разрешён лимитом)."""
    payload_json = json.dumps(response_payload, ensure_ascii=False)
    asyncio.create_task(
        _log_device_access(
            uuid=uuid,
            ip_address=client_ip,
            hwid=device_hwid,
            os=_plain_device_header(
                request.headers.get('x-forwarded-device-os', '')
                or request.headers.get('X-Forwarded-Device-OS', ''),
                limit=64,
            ),
            os_version=request.headers.get('x-forwarded-ver-os', '')
            or request.headers.get('X-Forwarded-Ver-OS', ''),
            model=request.headers.get('x-forwarded-device-model', '')
            or request.headers.get('X-Forwarded-Device-Model', ''),
            user_agent=device_user_agent,
            status_code=200,
            response_size=len(payload_json.encode('utf-8')),
        )
    )


@app.get("/api/settings/info", response_class=JSONResponse)
async def api_settings_info():
    """Конфиг страницы подписки (subpage), хранящийся в settings.subpage_config.

    Solid-and-stupid: всегда отдаёт то, что записано в админке. Решение,
    использовать этот конфиг или работать по своему .env, принимает САМ
    subpage по флагу API_CUSTOM_SETTINGS в его .env. Это правильный layering:
    единственный «потребитель» сам решает свою судьбу, а провайдер просто
    отдаёт данные.

    Если конфиг ещё не сохранён в админке — отдаём пустой скелет с дефолтными
    секциями (main/links/headers/stubs), subpage увидит пустые значения и
    воспользуется фолбэком на свой .env.

    Endpoint публичный (по решению владельца). Никаких чувствительных данных
    (типа bot_token, API-токенов панелей и т.п.) тут принципиально не отдаём.
    """
    try:
        raw_value = await get_db_setting_async('subpage_config', '')
        cfg: dict = {}
        if raw_value:
            try:
                parsed = json.loads(raw_value)
                if isinstance(parsed, dict):
                    cfg = parsed
            except (ValueError, TypeError):
                cfg = {}

        # Гарантируем, что верхнеуровневые секции всегда присутствуют —
        # это упрощает код subpage (он не делает .get на каждом поле).
        cfg.setdefault('main', {})
        cfg.setdefault('links', {})
        cfg.setdefault('headers', [])
        try:
            from web_admin.core.subpage_config import normalize_headers_list
            cfg['headers'] = normalize_headers_list(cfg.get('headers'))
        except ImportError:
            pass
        _st = cfg.setdefault('stubs', {})
        if not isinstance(_st, dict):
            _st = {}
            cfg['stubs'] = _st
        for _sk in ('HWID', 'UA', 'BLOCKED', 'DEVICE_LIMIT', 'EXPIRED', 'HWID_BLOCKED', 'DEVICE_TRASHED'):
            _st.setdefault(_sk, [])
        cfg.setdefault('info', {})
        return JSONResponse({'cfg': cfg})
    except Exception as e:
        logging.error(f"[/api/settings/info] Ошибка получения конфига subpage: {e}", exc_info=True)
        return JSONResponse({'error': 'internal', 'message': str(e)}, status_code=500)


@app.get("/api/settings/xray-json-client-policy", response_class=JSONResponse)
async def api_xray_json_client_policy():
    """Политика выдачи xrayConfig по User-Agent (для subpage и диагностики)."""
    try:
        policy = await _load_xray_json_client_policy()
        return JSONResponse({
            'mode': policy.get('mode') or 'apps',
            'markers': list(policy.get('markers') or ()),
            'ua_rules': policy.get('ua_rules') or '',
        })
    except Exception as e:
        logging.error(f"[/api/settings/xray-json-client-policy] {e}", exc_info=True)
        return JSONResponse({'error': 'internal', 'message': str(e)}, status_code=500)


@app.get("/api/check-blocked/{telegram_id}", response_class=JSONResponse)
async def check_blocked(telegram_id: int):
    # API endpoint для проверки блокировки пользователя
    is_blocked = await check_user_blocked_async(telegram_id)
    return JSONResponse({"is_blocked": is_blocked})


def _apply_info_url_template(template: str, user_id: int | str) -> str:
    """Подставляет только {user_id} — ссылки задаются целиком в админке."""
    out = str(template or '').strip()
    if not out:
        return ''
    return out.replace('{user_id}', str(user_id)).strip()


async def _load_subpage_info_config() -> dict:
    raw_value = await get_db_setting_async('subpage_config', '')
    cfg: dict = {}
    if raw_value:
        try:
            parsed = json.loads(raw_value)
            if isinstance(parsed, dict):
                cfg = parsed
        except (ValueError, TypeError):
            cfg = {}
    info = cfg.get('info') if isinstance(cfg.get('info'), dict) else {}
    main = cfg.get('main') if isinstance(cfg.get('main'), dict) else {}
    defaults = {
        'enabled': True,
        'sections': {
            'REDACTED_CONFIG_VALUE': True, 'devices': True, 'referral': True,
            'share': True, 'renew': True, 'faq': True,
        },
        'texts': {},
        'referral': {
            'link_bot': '',
            'link_site': '',
        },
        'renew': {'site_path': '/cabinet', 'bot_url': ''},
        'faq_items': [],
    }
    merged = {**defaults, **info}
    sec = info.get('sections') if isinstance(info.get('sections'), dict) else {}
    merged['sections'] = {**defaults['sections'], **sec}
    ref = info.get('referral') if isinstance(info.get('referral'), dict) else {}
    merged['referral'] = {
        'link_bot': str(ref.get('link_bot') or ref.get('link_bot_template') or '').strip(),
        'link_site': str(ref.get('link_site') or ref.get('link_site_template') or '').strip(),
    }
    renew = info.get('renew') if isinstance(info.get('renew'), dict) else {}
    merged['renew'] = {
        'site_path': str(renew.get('site_path') or '/cabinet').strip(),
        'bot_url': str(renew.get('bot_url') or renew.get('bot_url_template') or '').strip(),
    }
    texts = info.get('texts') if isinstance(info.get('texts'), dict) else {}
    merged['texts'] = texts
    faq = info.get('faq_items')
    merged['faq_items'] = faq if isinstance(faq, list) else []
    merged['_main'] = main
    return merged


async def _fetch_devices_for_info(uuid: str) -> tuple[list[dict], str | None]:
    """Список устройств без HWID/IP + ISO последнего access_time."""
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return [], None
    try:
        from devices.database import get_db_connection
        async with get_db_connection(read_only=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT hwid, os, os_version, model, user_agent, access_time, created_at
                FROM REDACTED_CONFIG_VALUE_access
                WHERE uuid = ?
                  AND hwid IS NOT NULL AND hwid != '' AND hwid != '-'
                ORDER BY datetime(access_time) DESC, datetime(created_at) DESC
                """,
                (uuid,),
            )
            rows = await cursor.fetchall()
        devices: list[dict] = []
        last_update: str | None = None
        for row in rows:
            dev = dict(row)
            access_time = str(dev.get('access_time') or '').strip()
            if access_time and not last_update:
                last_update = access_time
            devices.append({
                'os': str(dev.get('os') or '').strip(),
                'osVersion': str(dev.get('os_version') or '').strip(),
                'model': prettify_device_model(dev.get('model'), os=dev.get('os')),
                'userAgent': str(dev.get('user_agent') or '').strip()[:120],
                'accessTime': access_time,
                'createdAt': str(dev.get('created_at') or '').strip(),
            })
        return devices, last_update
    except Exception as e:
        logging.error(f'[/api/sub/info] devices for {uuid}: {e}')
        return [], None


async def _get_referral_count(telegram_id: int) -> int:
    conn = await _get_db_connection()
    if not conn or not telegram_id:
        return 0
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                'SELECT COUNT(*) FROM users WHERE invited_by = ?',
                (telegram_id,),
            )
            row = await cur.fetchone()
            return int(row[0]) if row else 0
    except Exception:
        return 0
    finally:
        await conn.close()


async def _get_subscription_traffic_for_info(
    sub_details: dict,
    http_client: httpx.AsyncClient | None = None,
    device_headers: dict | None = None,
) -> tuple[str, str, int, int]:
    traffic_used_str = '0'
    traffic_limit_str = 'Unlimited'
    traffic_used_bytes = 0
    traffic_limit_bytes = 0
    if sub_details.get('remnawave_short_uuid'):
        remnawave_data = await get_remnawave_subscription_data_async(
            sub_details['remnawave_short_uuid'], http_client, device_headers=device_headers,
        )
        if remnawave_data and remnawave_data.get('user'):
            user_data = remnawave_data['user']
            traffic_used_bytes = int(user_data.get('trafficUsedBytes') or 0)
            traffic_limit_bytes = int(user_data.get('trafficLimitBytes') or 0)
            if traffic_limit_bytes > 0:
                traffic_used_str = f'{traffic_used_bytes / (1024 ** 3):.2f} GiB'
                traffic_limit_str = f'{traffic_limit_bytes / (1024 ** 3):.2f} GiB'
            else:
                traffic_limit_str = 'Unlimited'
    return traffic_used_str, traffic_limit_str, traffic_used_bytes, traffic_limit_bytes


@app.get("/api/sub/{uuid}/info", response_class=JSONResponse)
async def api_get_subscription_info(uuid: str, request: Request):
    """Публичная сводка о подписке для /sub/{uuid}/info (без ключей и личных данных)."""
    info_cfg = await _load_subpage_info_config()
    main_cfg = info_cfg.get('_main') or {}
    if not info_cfg.get('enabled', True):
        return JSONResponse({'isFound': False, 'error': 'info_disabled'}, status_code=404)

    try:
        http_client = getattr(request.app.state, 'http_client', None)
        sub_details = await get_subscription_details_by_uuid_async(uuid)
        if not sub_details:
            return JSONResponse({'isFound': False}, status_code=404)

        if _user_is_blocked(sub_details):
            return JSONResponse({
                'isFound': True,
                'userStatus': 'BLOCKED',
                'meta': {
                    'projectName': str(main_cfg.get('PROJECT_NAME') or '').strip(),
                    'supportUrl': str(main_cfg.get('SUPPORT_URL') or '').strip(),
                },
            })

        alkatras_blocked, _ = await _alkatras_should_block(uuid, sub_details)
        if alkatras_blocked:
            return JSONResponse({
                'isFound': True,
                'userStatus': 'MAINTENANCE',
                'meta': {
                    'projectName': str(main_cfg.get('PROJECT_NAME') or '').strip(),
                    'supportUrl': str(main_cfg.get('SUPPORT_URL') or '').strip(),
                },
            })

        sections = info_cfg.get('sections') or {}
        texts = info_cfg.get('texts') or {}
        is_active = sub_details.get('sub_status') == 'Активна'
        limit_ip = int(sub_details.get('limit_ip') or 0)
        reg_type = _format_reg_type_label(sub_details)

        traffic_used_str, traffic_limit_str, traffic_used_bytes, traffic_limit_bytes = (
            await _get_subscription_traffic_for_info(
                sub_details, http_client, device_headers=await _rw_sync_device_headers(request),
            )
        )

        expires_at_str = ''
        end_iso = sub_details.get('end_date_iso')
        if end_iso:
            try:
                dt_e = datetime.fromisoformat(end_iso)
                if dt_e.tzinfo is None:
                    dt_e = dt_e.replace(tzinfo=timezone.utc)
                expires_at_str = dt_e.isoformat()
            except (ValueError, TypeError):
                expires_at_str = ''

        devices_list: list[dict] = []
        last_subscription_update: str | None = None
        hwid_limit_enabled = (await get_db_setting_async('hwid_limit_enabled', '0')) == '1'
        if sections.get('devices') and hwid_limit_enabled:
            devices_list, last_subscription_update = await _fetch_devices_for_info(uuid)

        device_count = len(devices_list)
        slots_free = limit_ip <= 0 or device_count < limit_ip
        show_share = bool(sections.get('share') and is_active and slots_free)

        subscription_url = await _subscription_page_url(uuid)
        connect_url = subscription_url

        telegram_id = 0
        try:
            telegram_id = int(sub_details.get('telegram_id') or 0)
        except (ValueError, TypeError):
            telegram_id = 0

        bot_username = (await get_db_setting_async('bot_username', '') or '').strip().lstrip('@')
        site_url = (
            str(main_cfg.get('WEBSITE_URL') or '').strip()
            or (await get_db_setting_async('website_url', '') or '').strip()
        ).rstrip('/')

        ref_cfg = info_cfg.get('referral') or {}
        referral_block: dict | None = None
        if sections.get('referral') and telegram_id > 0:
            try:
                join_days = int(await get_db_setting_async('ref_bonus_on_join_days', '3'))
            except (ValueError, TypeError):
                join_days = 3
            try:
                payment_days = int(await get_db_setting_async('ref_bonus_on_payment_days', '7'))
            except (ValueError, TypeError):
                payment_days = 7
            link_bot = _apply_info_url_template(
                ref_cfg.get('link_bot') or ref_cfg.get('link_bot_template', ''),
                telegram_id,
            )
            link_site = _apply_info_url_template(
                ref_cfg.get('link_site') or ref_cfg.get('link_site_template', ''),
                telegram_id,
            )
            referral_block = {
                'linkBot': link_bot,
                'linkSite': link_site,
                'invitedCount': await _get_referral_count(telegram_id),
                'bonusJoinDays': join_days if join_days > 0 else None,
                'bonusPaymentDays': payment_days if payment_days > 0 else None,
                'hint': str(texts.get('referral_hint') or '').strip(),
            }

        renew_block: dict | None = None
        if sections.get('renew'):
            renew_cfg = info_cfg.get('renew') or {}
            if reg_type == 'SITE':
                # site_path может быть полной ссылкой (https://сайт/cabinet) — тогда
                # используем как есть; либо относительным путём (/cabinet) — клеим к WEBSITE_URL.
                site_renew = str(renew_cfg.get('site_path') or '').strip()
                if site_renew.startswith(('http://', 'https://')):
                    renew_url = site_renew
                elif site_url:
                    site_path = site_renew or '/cabinet'
                    if not site_path.startswith('/'):
                        site_path = '/' + site_path
                    renew_url = f'{site_url}{site_path}'
                else:
                    renew_url = ''
                renew_label = str(texts.get('renew_label_site') or 'Продлить на сайте').strip()
            else:
                renew_url = str(
                    renew_cfg.get('bot_url') or renew_cfg.get('bot_url_template') or ''
                ).strip()
                if not renew_url:
                    renew_url = f'https://t.me/{bot_username}' if bot_username else ''
                renew_label = str(texts.get('renew_label_tg') or 'Продлить в Telegram').strip()
            if renew_url:
                renew_block = {'label': renew_label, 'url': renew_url}

        faq_items = []
        if sections.get('faq'):
            for item in info_cfg.get('faq_items') or []:
                if not isinstance(item, dict) or not item.get('enabled', True):
                    continue
                title = str(item.get('title') or '').strip()
                if not title:
                    continue
                faq_items.append({
                    'id': str(item.get('id') or ''),
                    'title': title,
                    'heading': str(item.get('heading') or title).strip(),
                    'image': str(item.get('image') or '').strip(),
                    'html': str(item.get('html') or '').strip(),
                })

        response = {
            'isFound': True,
            'userStatus': 'BLOCKED' if _user_is_blocked(sub_details) else (
                'EXPIRED' if not is_active else 'ACTIVE'
            ),
            'REDACTED_CONFIG_VALUE': {
                'isActive': is_active,
                'daysLeft': int(sub_details.get('days_left') or 0),
                'timeLeftStr': str(sub_details.get('time_left_str') or '').strip(),
                'expiresAt': expires_at_str,
                'endDateMsk': str(sub_details.get('end_date_msk_str') or '').strip(),
                'subStatus': str(sub_details.get('sub_status') or '').strip(),
                'trafficUsed': traffic_used_str,
                'trafficLimit': traffic_limit_str,
                'trafficUsedBytes': traffic_used_bytes,
                'trafficLimitBytes': traffic_limit_bytes,
                'limitIp': limit_ip,
                'limitIpDisplay': str(sub_details.get('limit_ip_display') or 'Без лимита'),
                'deviceCount': device_count,
                'slotsFree': slots_free,
                'regType': reg_type,
                'lastSubscriptionUpdate': last_subscription_update,
            },
            'devices': {
                'enabled': bool(sections.get('devices') and hwid_limit_enabled),
                'count': device_count,
                'limit': limit_ip,
                'items': devices_list,
                'emptyText': str(texts.get('devices_empty') or '').strip(),
            },
            'referral': referral_block,
            'share': {
                'enabled': show_share,
                'REDACTED_CONFIG_VALUEUrl': subscription_url if show_share else '',
                'hint': str(texts.get('share_hint') or '').strip(),
            },
            'renew': renew_block,
            'faq': faq_items,
            'meta': {
                'projectName': str(main_cfg.get('PROJECT_NAME') or '').strip(),
                'supportUrl': str(main_cfg.get('SUPPORT_URL') or '').strip(),
                'pageTitle': str(texts.get('page_title') or 'О подписке').strip(),
                'lastUpdateLabel': str(texts.get('last_update_label') or 'Последнее обновление подписки').strip(),
                'connectUrl': connect_url,
            },
        }
        return JSONResponse(response)
    except Exception as e:
        logging.error(f'[/api/sub/{uuid}/info] {e}', exc_info=True)
        return JSONResponse({'isFound': False, 'error': 'internal'}, status_code=500)


@app.get("/api/sub/{uuid}", response_class=JSONResponse)
async def api_get_subscription(uuid: str, request: Request):
    """
    API endpoint для получения данных подписки в формате JSON (Remnawave-совместимый формат).
    """
    # Извлекаем данные устройства из заголовков для логирования (до обработки запроса)
    device_hwid = _plain_device_header(
        request.headers.get('x-forwarded-hwid', '') or request.headers.get('X-Forwarded-HWID', ''),
        hwid=True,
    )
    device_user_agent = _plain_device_header(
        request.headers.get('x-forwarded-user-agent', '') or request.headers.get('X-Forwarded-User-Agent', '') or request.headers.get('user-agent', ''),
        limit=512,
    )
    client_ip = _plain_device_header(
        request.headers.get('x-forwarded-for', '').split(',')[0].strip() if request.headers.get('x-forwarded-for') else '',
        limit=64,
    )
    if not client_ip and request.client:
        client_ip = request.client.host
    if not client_ip:
        client_ip = 'unknown'
    
    try:
        http_client = getattr(request.app.state, 'http_client', None)
        sub_details = await get_subscription_details_by_uuid_async(uuid)
        if not sub_details:
            # Логируем 404 для устройств
            if SUBSCRIPTION_LOG_AVAILABLE and (device_hwid or (device_user_agent and not is_browser(device_user_agent))):
                asyncio.create_task(
                    _log_device_access(
                        uuid=uuid,
                        ip_address=client_ip,
                        hwid=device_hwid,
                        os=request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', ''),
                        os_version=request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', ''),
                        model=request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', ''),
                        user_agent=device_user_agent,
                        status_code=404,
                        response_size=0,
                    )
                )
            return JSONResponse({"isFound": False}, status_code=404)

        # Корзина устройств: клиент удалил это устройство — заглушка, без регистрации HWID
        if await _device_trashed(uuid, device_hwid, device_user_agent):
            logging.info(f"[TRASH] stub: uuid={uuid} hwid={device_hwid[:16]}...")
            return JSONResponse(
                await _build_hwid_blocked_response_dict(
                    uuid, sub_details, reason='DEVICE_TRASHED', user_status='DEVICE_REMOVED',
                    hwid=device_hwid,
                ),
                headers={'Cache-Control': 'no-store'},
            )

        # Подключена Remnawave Admin — чёрный список HWID и накрутку триалов решает она.
        # Свои анализаторы бота в этом режиме выключены. Заглушки — на прежних местах.
        rwa_admin = admin_gate.is_configured()
        admin_stub = (
            await _admin_stub_reason(uuid, sub_details, device_hwid, device_user_agent, http_client)
            if rwa_admin else None
        )
        if admin_stub == 'hwid_blacklist':
            blocked_response = await _build_hwid_blocked_response_dict(uuid, sub_details)
            if SUBSCRIPTION_LOG_AVAILABLE and (device_hwid or (device_user_agent and not is_browser(device_user_agent))):
                _schedule_device_access_log(
                    uuid, request, client_ip, device_hwid, device_user_agent, blocked_response
                )
            return JSONResponse(blocked_response)

        # Глобальный blocklist HWID (до проверки блокировки пользователя)
        if (
            not rwa_admin
            and SUBSCRIPTION_LOG_AVAILABLE
            and _hwid_blocklist_enforced(device_hwid, device_user_agent)
        ):
            try:
                from devices.database import is_hwid_blocked
                if await is_hwid_blocked(device_hwid):
                    blocked_response = await _build_hwid_blocked_response_dict(uuid, sub_details)
                    if device_hwid or (device_user_agent and not is_browser(device_user_agent)):
                        blocked_response_json = json.dumps(blocked_response, ensure_ascii=False)
                        asyncio.create_task(
                            _log_device_access(
                                uuid=uuid,
                                ip_address=client_ip,
                                hwid=device_hwid,
                                os=request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', ''),
                                os_version=request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', ''),
                                model=request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', ''),
                                user_agent=device_user_agent,
                                status_code=200,
                                response_size=len(blocked_response_json.encode('utf-8')),
                            )
                        )
                    return JSONResponse(blocked_response)
            except Exception as e:
                logging.warning(f"[HWID] blocklist check failed for {uuid}: {e}")

        # Проверяем блокировку пользователя (важнее срока подписки в БД)
        if _user_is_blocked(sub_details):
            # Пользователь заблокирован — возвращаем кастомные заглушки
            # (редактируются в /settings/subpage → секция «Заглушки подписки»).
            _blocked_labels = await _get_xuiweb_stub_texts('BLOCKED')
            _blocked_links = _build_stub_links(_blocked_labels)

            connect_url = await get_db_setting_async('sub_page_url', 'https://vpn.example.com')
            subscription_url = f"{connect_url.rstrip('/')}/sub/{uuid}"
            
            user_fields = await _api_user_fields(sub_details, uuid)
            blocked_response = {
                "isFound": True,
                "user": {
                    "shortUuid": uuid,
                    "daysLeft": 0,
                    "trafficUsed": "0",
                    "trafficLimit": "0",
                    "lifetimeTrafficUsed": "0",
                    "lifetimeTrafficUsedBytes": "0",
                    "trafficLimitBytes": "0",
                    "trafficUsedBytes": "0",
                    "username": sub_details.get('username', ''),
                    "expiresAt": "",
                    "isActive": False,
                    "userStatus": "BLOCKED",
                    "trafficLimitStrategy": "NO_RESET",
                    **user_fields,
                },
                "links": _blocked_links,
                "ssConfLinks": {},
                "REDACTED_CONFIG_VALUEUrl": subscription_url
            }
            
            # Логируем блокировку для устройств
            if SUBSCRIPTION_LOG_AVAILABLE and (device_hwid or (device_user_agent and not is_browser(device_user_agent))):
                blocked_response_json = json.dumps(blocked_response, ensure_ascii=False)
                asyncio.create_task(
                    _log_device_access(
                        uuid=uuid,
                        ip_address=client_ip,
                        hwid=device_hwid,
                        os=request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', ''),
                        os_version=request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', ''),
                        model=request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', ''),
                        user_agent=device_user_agent,
                        status_code=200,  # HTTP 200, но статус BLOCKED в данных
                        response_size=len(blocked_response_json.encode('utf-8'))
                    )
                )
            
            return JSONResponse(blocked_response)

        alkatras_blocked, alkatras_response = await _alkatras_should_block(uuid, sub_details)
        if alkatras_blocked and alkatras_response:
            if SUBSCRIPTION_LOG_AVAILABLE and (device_hwid or (device_user_agent and not is_browser(device_user_agent))):
                _schedule_device_access_log(
                    uuid, request, client_ip, device_hwid, device_user_agent, alkatras_response
                )
            return JSONResponse(alkatras_response)

        # ── Подписка истекла (дата в БД) ───────────────────────────────────────
        hwid_limit_enabled = await get_db_setting_async('hwid_limit_enabled', '0')
        limit_ip = int(sub_details.get('limit_ip') or 0)
        device_os = request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', '')
        device_os_ver = request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', '')
        device_model = request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', '')

        if sub_details.get('sub_status') == 'Истекла':
            # При включённом HWID-лимите: учтённые устройства → EXPIRED, новые сверх лимита → DEVICE_LIMIT.
            hwid_allowed = True
            if _hwid_limit_enforced(hwid_limit_enabled, limit_ip, device_hwid, device_user_agent):
                hwid_allowed = await check_hwid_allowed(
                    uuid, device_hwid, limit_ip,
                    os=device_os, model=device_model, user_agent=device_user_agent,
                    os_version=device_os_ver,
                )
                if not hwid_allowed:
                    limit_response = await _build_device_limit_response_dict(
                        uuid, sub_details, http_client,
                    )
                    return JSONResponse(limit_response)

            expired_response = await _build_expired_response_dict(uuid, sub_details)
            if (
                SUBSCRIPTION_LOG_AVAILABLE
                and hwid_allowed
                and (device_hwid or (device_user_agent and not is_browser(device_user_agent)))
            ):
                _schedule_device_access_log(
                    uuid, request, client_ip, device_hwid, device_user_agent, expired_response
                )

            return JSONResponse(expired_response)

        # ── HWID-лимит (активная подписка) ─────────────────────────────────────
        if _hwid_limit_enforced(hwid_limit_enabled, limit_ip, device_hwid, device_user_agent):
            if not await check_hwid_allowed(
                uuid, device_hwid, limit_ip,
                os=device_os, model=device_model, user_agent=device_user_agent,
                os_version=device_os_ver,
            ):
                limit_response = await _build_device_limit_response_dict(
                    uuid, sub_details, http_client,
                )
                return JSONResponse(limit_response)

        if rwa_admin:
            trial_abuse_blocked = admin_stub == 'trial_abuse'
            trial_abuse_response = (
                await _build_hwid_blocked_response_dict(uuid, sub_details) if trial_abuse_blocked else None
            )
        else:
            trial_abuse_blocked, trial_abuse_response = await _trial_hwid_abuse_should_block(
                uuid, sub_details, device_hwid, device_user_agent,
            )
        if trial_abuse_blocked and trial_abuse_response:
            if SUBSCRIPTION_LOG_AVAILABLE and (device_hwid or (device_user_agent and not is_browser(device_user_agent))):
                _schedule_device_access_log(
                    uuid, request, client_ip, device_hwid, device_user_agent, trial_abuse_response
                )
            return JSONResponse(trial_abuse_response)

        short_uuid = sub_details.get('remnawave_short_uuid') or uuid
        if not sub_details.get('remnawave_short_uuid'):
            logging.warning(f"[API/sub] remnawave_short_uuid не задан для {uuid}, используем xui_client_uuid")

        rw_device_headers = await _rw_sync_device_headers(request)
        remnawave_data = await get_remnawave_subscription_data_async(
            short_uuid, http_client, device_headers=rw_device_headers,
        )

        server_links = []
        if remnawave_data and remnawave_data.get('isFound'):
            server_links = _filter_remnawave_links(remnawave_data.get('links', []))

        # Доп. ссылки собираем отдельно: дедуп не должен их переставлять или выкидывать.
        extra_links: list[str] = []
        if _subscription_eligible_for_extra_links(sub_details):
            node_password = str(sub_details.get('password_node') or '')
            tgid = sub_details.get('telegram_id')

            def _take_extra(raw_link: str) -> None:
                filled = _fill_extra_link(raw_link, uuid, node_password, tgid)
                if filled and _extra_link_for_client(filled, device_user_agent):
                    extra_links.append(filled)

            if extra_links_json := await get_db_setting_async('sub_extra_links_active'):
                try:
                    for raw_link in json.loads(extra_links_json):
                        if raw_link:
                            _take_extra(raw_link)
                except Exception:
                    pass
            if single_extra := await get_db_setting_async('sub_extra_link_active'):
                if single_extra.strip():
                    _take_extra(single_extra.strip())

        extra_position = (
            await get_db_setting_async('sub_extra_links_position', 'bottom') or 'bottom'
        ).strip().lower()
        if extra_position != 'top':
            extra_position = 'bottom'

        if server_links and await get_db_setting_async('sub_link_dedup_enabled', '0') == '1':
            dedup_mode = await get_db_setting_async('sub_link_dedup_mode', 'random')
            before_dedup = len(server_links)
            dedup_mode_norm = (dedup_mode or '').strip().lower()
            host_stats = text_link_host_cache if dedup_mode_norm == 'online' else None
            online_threshold = 100
            if dedup_mode_norm == 'online':
                try:
                    online_threshold = int(
                        await get_db_setting_async('sub_link_dedup_online_threshold', '100'),
                    )
                except (TypeError, ValueError):
                    online_threshold = 100
            server_links = deduplicate_subscription_links(
                server_links,
                dedup_mode,
                host_stats=host_stats,
                online_threshold=online_threshold,
            )
            if len(server_links) != before_dedup:
                logging.info(
                    '[link_dedup] %s: %s → %s links (mode=%s)',
                    uuid, before_dedup, len(server_links), dedup_mode,
                )
        
        # Нет ссылок после Remnawave и extra links — 503 (subpage отдаст 404 приложению,
        # чтобы не перезаписать уже работающие серверы заглушкой).
        # Текстовые ключи клиента сюда не подмешиваем: иначе при пустой панели
        # приложение сохранило бы только их вместо прежней подписки.
        if extra_position == 'top' and extra_links:
            server_links = extra_links + server_links

        if not any(
            link.strip() and not link.strip().startswith('#')
            for link in (*server_links, *extra_links)
        ):
            logging.warning(
                f"[API/sub] Нет ссылок для {uuid} (Remnawave недоступен или пустой ответ) — 503"
            )
            return JSONResponse(
                {"isFound": False, "error": "remnawave_unavailable"},
                status_code=503,
            )

        if _subscription_eligible_for_extra_links(sub_details):
            for personal_link in await _load_user_text_keys(sub_details.get('telegram_id')):
                if personal_link not in server_links:
                    server_links.append(personal_link)

        if extra_position == 'bottom' and extra_links:
            server_links.extend(link for link in extra_links if link not in server_links)

        host_load_on = (await get_db_setting_async('host_load_enabled', '0')) == '1'
        load_cache = text_link_host_cache if host_load_on else None
        server_links = [apply_host_load(link, load_cache) for link in server_links]

        # Формируем данные пользователя
        end_date_iso = sub_details.get('end_date_iso')
        is_active = sub_details.get('sub_status') == 'Активна'
        days_left = sub_details.get('days_left', 0)
        
        # Форматируем дату окончания в ISO формат
        expires_at = None
        if end_date_iso:
            try:
                dt_obj = datetime.fromisoformat(end_date_iso)
                if dt_obj.tzinfo is None:
                    dt_obj = dt_obj.replace(tzinfo=timezone.utc)
                expires_at = dt_obj.isoformat()
            except (ValueError, TypeError):
                expires_at = None
        
        # Определяем статус пользователя
        if _user_is_blocked(sub_details):
            user_status = "BLOCKED"
        elif is_active:
            user_status = "ACTIVE"
        else:
            user_status = "EXPIRED"
        
        # Форматируем трафик
        traffic_used_bytes = 0
        traffic_limit_bytes = 0
        traffic_used_str = "0"
        traffic_limit_str = "Unlimited"
        
        # Данные о трафике из Remnawave
        if remnawave_data:
            user_data = remnawave_data.get('user', {})
            traffic_used_bytes = user_data.get('trafficUsedBytes', 0)
            traffic_limit_bytes = user_data.get('trafficLimitBytes', 0)
            try:
                traffic_used_bytes = int(traffic_used_bytes) if traffic_used_bytes else 0
                traffic_limit_bytes = int(traffic_limit_bytes) if traffic_limit_bytes else 0
            except (ValueError, TypeError):
                traffic_used_bytes = 0
                traffic_limit_bytes = 0
            
            if traffic_limit_bytes > 0:
                traffic_used_gb = traffic_used_bytes / (1024 ** 3)
                traffic_limit_gb = traffic_limit_bytes / (1024 ** 3)
                traffic_used_str = f"{traffic_used_gb:.2f} GiB"
                traffic_limit_str = f"{traffic_limit_gb:.2f} GiB"
            else:
                traffic_limit_str = "Unlimited"
        
        # Используем полный UUID как shortUuid
        short_uuid = uuid
        
        # Формируем URL подписки
        connect_url = await get_db_setting_async('sub_page_url', 'https://vpn.example.com')
        subscription_url = f"{connect_url.rstrip('/')}/sub/{uuid}"
        
        # Формируем limit_ip_display
        limit_ip = sub_details.get('limit_ip')
        limit_ip_display = str(limit_ip) if limit_ip and limit_ip > 0 else "Без лимита"
        
        # Xray JSON — для выбранных клиентов (User-Agent)
        xray_json_enabled = await get_db_setting_async('xray_json_enabled', '0')
        xray_balancer_enabled = await get_db_setting_async('xray_balancer_enabled', '0')
        json_client_policy = await _load_xray_json_client_policy()
        wants_xray_json = (
            xray_json_enabled == '1'
            and should_give_xray_json(
                device_user_agent,
                mode=str(json_client_policy.get('mode') or 'apps'),
                allowed_markers=json_client_policy.get('markers') or (),
                ua_rules=json_client_policy.get('ua_rules') or '',
                is_browser_fn=is_browser,
            )
        )
        xray_config_result = None
        if wants_xray_json and sub_details.get('remnawave_short_uuid'):
            _rw_short_uuid = sub_details['remnawave_short_uuid']
            _rw_json_headers = _rw_merge_device_headers({'Accept': 'application/json'}, rw_device_headers)
            _rw_sdk = await _remnawave_sdk.get()
            if _rw_sdk and REMNAWAVE_SDK_AVAILABLE:
                try:
                    if rw_device_headers:
                        _rw_resp = await _rw_sdk.subscription.client.get(
                            f'/sub/{_rw_short_uuid}/json',
                            headers=_rw_json_headers,
                            timeout=10.0,
                        )
                        if _rw_resp.status_code == 200 and _rw_resp.text.strip():
                            try:
                                xray_config_result = _rw_resp.json()
                            except Exception:
                                xray_config_result = json.loads(_rw_resp.text)
                            _log_rw_hwid_headers_forwarded('/json', _rw_short_uuid, rw_device_headers, _rw_resp)
                            logging.info(f"[REMNAWAVE] Xray JSON получен через SDK для {uuid} ({_rw_short_uuid})")
                        else:
                            logging.warning(f"[REMNAWAVE] SDK /json вернул {_rw_resp.status_code}")
                    else:
                        _rw_json_str = await _rw_sdk.subscription.get_subscription_by_client_type(
                            short_uuid=_rw_short_uuid,
                            client_type=RemnawaveClientType.JSON,
                        )
                        if _rw_json_str:
                            try:
                                xray_config_result = json.loads(_rw_json_str)
                            except Exception:
                                xray_config_result = _rw_json_str
                            logging.info(f"[REMNAWAVE] Xray JSON получен через SDK для {uuid} ({_rw_short_uuid})")
                except Exception as xe:
                    logging.warning(f"[REMNAWAVE] SDK ошибка Xray JSON, fallback на HTTP: {xe}")
            if xray_config_result is None:
                _rw_base_url = await get_db_setting_async('remnawave_base_url')
                _rw_token = await get_db_setting_async('remnawave_api_token')
                if _rw_base_url:
                    try:
                        _rw_api_url = f"{_rw_base_url.rstrip('/')}/api/sub/{_rw_short_uuid}/json"
                        _rw_headers = dict(_rw_json_headers)
                        if _rw_token:
                            _rw_headers["Authorization"] = f"Bearer {_rw_token}"
                        async with httpx.AsyncClient(timeout=10.0, verify=False) as _rw_client:
                            _rw_resp = await _rw_client.get(_rw_api_url, headers=_rw_headers)
                        if _rw_resp.status_code == 200:
                            try:
                                xray_config_result = _rw_resp.json()
                            except Exception:
                                xray_config_result = json.loads(_rw_resp.text)
                            _log_rw_hwid_headers_forwarded('/json', _rw_short_uuid, rw_device_headers, _rw_resp)
                            logging.info(f"[REMNAWAVE] Xray JSON получен через HTTP для {uuid} ({_rw_short_uuid})")
                        else:
                            logging.warning(f"[REMNAWAVE] /api/sub/{_rw_short_uuid}/json вернул {_rw_resp.status_code}")
                    except Exception as xe:
                        logging.error(f"[REMNAWAVE] Ошибка получения Xray JSON для {uuid}: {xe}")

            if (
                xray_config_result is not None
                and await get_db_setting_async('sub_link_dedup_enabled', '0') == '1'
                and await get_db_setting_async('sub_link_dedup_json', '0') == '1'
            ):
                try:
                    dedup_mode = await get_db_setting_async('sub_link_dedup_mode', 'random')
                    dedup_mode_norm = (dedup_mode or '').strip().lower()
                    host_stats = text_link_host_cache if dedup_mode_norm == 'online' else None
                    online_threshold = 100
                    if dedup_mode_norm == 'online':
                        online_threshold = _parse_int_setting(
                            await get_db_setting_async('sub_link_dedup_online_threshold', '100'),
                            100,
                        )
                    before_json = (
                        len(xray_config_result)
                        if isinstance(xray_config_result, list)
                        else 1
                    )
                    xray_config_result = deduplicate_xray_configs(
                        xray_config_result,
                        dedup_mode_norm,
                        host_stats=host_stats,
                        online_threshold=online_threshold,
                    )
                    after_json = (
                        len(xray_config_result)
                        if isinstance(xray_config_result, list)
                        else (1 if xray_config_result else 0)
                    )
                    if after_json != before_json:
                        logging.info(
                            '[link_dedup] json %s: %s → %s configs (mode=%s)',
                            uuid, before_json, after_json, dedup_mode_norm,
                        )
                except Exception as je:
                    logging.error(f"[link_dedup] JSON для {uuid}: {je}", exc_info=True)

            if (
                xray_config_result is not None
                and xray_balancer_enabled == '1'
                and XRAY_BALANCER_AVAILABLE
            ):
                try:
                    _rw_base_url = await get_db_setting_async('remnawave_base_url')
                    _rw_token = await get_db_setting_async('remnawave_api_token')
                    _balancer_options = await _load_balancer_options()
                    logging.info(
                        '[BALANCER] settings dns=%s queryStrategy=%s domainStrategy=%s',
                        _balancer_options.balancer.dns_servers,
                        _balancer_options.balancer.dns_query_strategy,
                        _balancer_options.balancer.domain_strategy,
                    )
                    xray_config_result = await apply_xray_balancer(
                        xray_config_result,
                        rw_base_url=_rw_base_url,
                        rw_token=_rw_token,
                        http_client=http_client,
                        options=_balancer_options,
                    )
                    logging.info(f"[BALANCER] Xray JSON пересобран для {uuid}")
                except Exception as be:
                    logging.error(f"[BALANCER] Ошибка балансировки для {uuid}: {be}", exc_info=True)

            if xray_config_result is not None:
                host_load_on_json = (await get_db_setting_async('host_load_enabled', '0')) == '1'
                xray_config_result = apply_host_load_xray(
                    xray_config_result,
                    text_link_host_cache if host_load_on_json else None,
                )

        # Формируем ответ
        user_fields = await _api_user_fields(sub_details, uuid)
        response_data = {
            "isFound": True,
            "user": {
                "shortUuid": short_uuid,
                "daysLeft": days_left,
                "trafficUsed": traffic_used_str,
                "trafficLimit": traffic_limit_str,
                "lifetimeTrafficUsed": traffic_used_str,
                "lifetimeTrafficUsedBytes": str(traffic_used_bytes),
                "trafficLimitBytes": str(traffic_limit_bytes) if traffic_limit_bytes > 0 else "0",
                "trafficUsedBytes": str(traffic_used_bytes),
                "username": sub_details.get('username', ''),
                "expiresAt": expires_at or "",
                "isActive": is_active,
                "userStatus": user_status,
                "trafficLimitStrategy": "NO_RESET",
                "limitIp": limit_ip or 0,
                "limitIpDisplay": limit_ip_display,
                **user_fields,
            },
            "links": server_links,
            "ssConfLinks": {},
            "REDACTED_CONFIG_VALUEUrl": subscription_url,
            **({"xrayConfig": xray_config_result} if xray_config_result else {})
        }
        
        # Логируем данные устройства в БД (если доступен REDACTED_CONFIG_VALUE_log_parser)
        # Делаем это асинхронно, чтобы не блокировать ответ API
        if SUBSCRIPTION_LOG_AVAILABLE:
            try:
                # Извлекаем данные устройства из заголовков, переданных от subpage
                device_hwid = request.headers.get('x-forwarded-hwid', '') or request.headers.get('X-Forwarded-HWID', '')
                device_os = request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', '')
                device_os_ver = request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', '')
                device_model = request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', '')
                device_user_agent = request.headers.get('x-forwarded-user-agent', '') or request.headers.get('X-Forwarded-User-Agent', '') or request.headers.get('user-agent', '')
                
                # Получаем IP адрес клиента (из X-Forwarded-For или напрямую)
                client_ip = request.headers.get('x-forwarded-for', '').split(',')[0].strip() if request.headers.get('x-forwarded-for') else ''
                if not client_ip and request.client:
                    client_ip = request.client.host
                if not client_ip:
                    client_ip = 'unknown'
                
                # Записываем только если есть данные об устройстве (HWID или User-Agent указывает на VPN клиента)
                # Исключаем браузеры, чтобы не засорять БД
                if device_hwid or (device_user_agent and not is_browser(device_user_agent)):
                    # Вычисляем размер ответа
                    response_json_str = json.dumps(response_data, ensure_ascii=False)
                    response_size = len(response_json_str.encode('utf-8'))
                    
                    # Записываем в БД асинхронно (не блокируя ответ)
                    asyncio.create_task(
                        _log_device_access(
                            uuid=uuid,
                            ip_address=client_ip,
                            hwid=device_hwid,
                            os=device_os,
                            os_version=device_os_ver,
                            model=device_model,
                            user_agent=device_user_agent,
                            status_code=200,
                            response_size=response_size
                        )
                    )
            except Exception as log_err:
                # Логируем ошибку, но не прерываем выполнение
                logging.debug(f"Ошибка логирования устройства для {uuid}: {log_err}")
        
        return JSONResponse(response_data)
        
    except Exception as e:
        logging.error(f"Error in api_get_REDACTED_CONFIG_VALUE for UUID {uuid}: {e}", exc_info=True)
        error_response_data = {
            "isFound": False,
            "user": None,
            "links": [],
            "ssConfLinks": {},
            "REDACTED_CONFIG_VALUEUrl": None,
            "error": str(e)
        }
        
        # Логируем ошибку для устройств
        if SUBSCRIPTION_LOG_AVAILABLE and (device_hwid or (device_user_agent and not is_browser(device_user_agent))):
            error_response_json = json.dumps(error_response_data, ensure_ascii=False)
            asyncio.create_task(
                _log_device_access(
                    uuid=uuid,
                    ip_address=client_ip,
                    hwid=device_hwid,
                    os=request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', ''),
                    os_version=request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', ''),
                    model=request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', ''),
                    user_agent=device_user_agent,
                    status_code=500,
                    response_size=len(error_response_json.encode('utf-8'))
                )
            )
        
        return JSONResponse(error_response_data, status_code=500)


@app.post("/api/sub/{uuid}/log-device", response_class=JSONResponse)
async def api_log_device_access(uuid: str, request: Request):
    """
    Endpoint для логирования устройства при ответе из кэша subpage.
    Subpage вызывает его fire-and-forget, когда отдаёт данные из кэша — чтобы xuiweb записал в REDACTED_CONFIG_VALUE_access.db.
    """
    if not SUBSCRIPTION_LOG_AVAILABLE:
        return JSONResponse({"ok": True})
    try:
        device_hwid = _plain_device_header(
            request.headers.get('x-forwarded-hwid', '') or request.headers.get('X-Forwarded-HWID', ''),
            hwid=True,
        )
        device_os = _plain_device_header(
            request.headers.get('x-forwarded-device-os', '') or request.headers.get('X-Forwarded-Device-OS', ''),
            limit=64,
        )
        device_os_ver = _plain_device_header(
            request.headers.get('x-forwarded-ver-os', '') or request.headers.get('X-Forwarded-Ver-OS', ''),
            limit=64,
        )
        device_model = _plain_device_header(
            request.headers.get('x-forwarded-device-model', '') or request.headers.get('X-Forwarded-Device-Model', ''),
            limit=128,
        )
        device_user_agent = _plain_device_header(
            request.headers.get('x-forwarded-user-agent', '') or request.headers.get('X-Forwarded-User-Agent', '') or request.headers.get('user-agent', ''),
            limit=512,
        )
        client_ip = _plain_device_header(
            request.headers.get('x-forwarded-for', '').split(',')[0].strip() if request.headers.get('x-forwarded-for') else '',
            limit=64,
        )
        if not client_ip and request.client:
            client_ip = request.client.host
        if not client_ip:
            client_ip = 'unknown'
        if device_hwid or (device_user_agent and not is_browser(device_user_agent)):
            if await _device_trashed(uuid, device_hwid, device_user_agent):
                logging.info(f"[TRASH] log-device: отклонён hwid={device_hwid[:16]}... для {uuid}")
                return JSONResponse({"ok": True, "blocked": True, "trashed": True})
            # HWID blocklist: не логируем заблокированные устройства как активные
            if device_hwid and not is_browser(device_user_agent):
                try:
                    from devices.database import is_hwid_blocked
                    if await is_hwid_blocked(device_hwid):
                        logging.info(
                            f"[HWID] log-device: отклонён hwid={device_hwid[:16]}... "
                            f"для {uuid} (blocklist)"
                        )
                        return JSONResponse({"ok": True, "blocked": True})
                except Exception as e:
                    logging.debug(f"[HWID] log-device blocklist check: {e}")
            # HWID-лимит: не пишем «лишние» устройства (в т.ч. при EXPIRED из кэша subpage).
            if device_hwid and not is_browser(device_user_agent):
                hwid_limit_enabled = await get_db_setting_async('hwid_limit_enabled', '0')
                sub_details = await get_subscription_details_by_uuid_async(uuid)
                limit_ip = int(sub_details.get('limit_ip') or 0) if sub_details else 0
                if _hwid_limit_enforced(hwid_limit_enabled, limit_ip, device_hwid, device_user_agent):
                    if not await check_hwid_allowed(
                        uuid, device_hwid, limit_ip,
                        os=device_os, model=device_model, user_agent=device_user_agent,
                        os_version=device_os_ver,
                    ):
                        logging.info(
                            f"[HWID] log-device: отклонён hwid={device_hwid[:16]}... "
                            f"для {uuid} (лимит {limit_ip})"
                        )
                        return JSONResponse({"ok": True, "blocked": True})

            # response_size берём из body если передан (subpage передаёт размер JSON)
            body = await request.body()
            try:
                data = json.loads(body) if body else {}
                response_size = data.get('response_size', 0)
            except Exception:
                response_size = 0
            await _log_device_access(
                uuid=uuid, ip_address=client_ip, hwid=device_hwid,
                os=device_os, os_version=device_os_ver, model=device_model,
                user_agent=device_user_agent, status_code=200, response_size=response_size
            )
    except Exception as e:
        logging.debug(f"Ошибка записи устройства для {uuid}: {e}")
    return JSONResponse({"ok": True})


if __name__ == '__main__':
    import uvicorn
    logging.info("Subscription API: модуль обработки подписок запущен.")
    uvicorn.run("run:app", host='REDACTED_CONFIG_VALUE', port=8282)