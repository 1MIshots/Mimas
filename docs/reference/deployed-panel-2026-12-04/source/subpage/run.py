import asyncio
import copy
import os
import re
import base64
import hashlib
import json
import logging
import time
from urllib.parse import quote, quote_plus, unquote, urlparse
from io import BytesIO
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional, Any
import httpx
import qrcode
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

# Импортируем модули кэширования и защиты
from cache.cache_manager import (
    init_cache_manager,
    close_cache_manager,
    get_subscription_cache as get_cache,
    save_subscription_cache as save_cache,
    cleanup_expired_cache as cleanup_cache
)
from cache.settings_cache import (
    get_remote_cfg_cache,
    save_remote_cfg_cache,
    get_xray_policy_cache,
    save_xray_policy_cache,
    try_acquire_settings_lock,
    release_settings_lock,
    wait_for_remote_cfg_cache,
    wait_for_xray_policy_cache,
)
from cache.redis_cache import is_available as redis_is_available
from security.rate_limiter import (
    init_rate_limiter,
    rate_limit_middleware
)
from security.ip_filter import (
    init_ip_filter,
    check_ip_middleware
)
from security.uuid_validator import is_valid_uuid, validate_uuid
from security.debounce import (
    init_debounce,
    check_debounce
)


_DEVICE_HEADER_UNSAFE = re.compile(r'[<>"\'`\\\x00-\x1f\x7f]')


def _clean_device_text(raw: str, limit: int) -> str:
    text = _DEVICE_HEADER_UNSAFE.sub('', raw or '')
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:limit]


def _sanitize_client_device(hwid: str, os_name: str, os_ver: str, model: str, user_agent: str):
    """Кавычки и теги из заголовков клиента не уходят в xuiweb.

    Своя копия правил, без импорта devices: subpage стоит отдельно от бота.
    """
    hwid_text = (hwid or '').strip()
    if _DEVICE_HEADER_UNSAFE.search(hwid_text):
        hwid_text = ''
    else:
        hwid_text = hwid_text[:256]
    return (
        hwid_text,
        _clean_device_text(os_name, 64),
        _clean_device_text(os_ver, 64),
        _clean_device_text(model, 128),
        _clean_device_text(user_agent, 512),
    )


async def _log_device_to_api(uuid: str, client_hwid: str, client_os: str, client_os_ver: str,
                              client_model: str, user_agent: str, client_ip: str, response_size: int):
    """Fire-and-forget: отправляет данные устройства в xuiweb для записи в REDACTED_CONFIG_VALUE_access.db (при ответе из кэша)."""
    if not client_hwid and (not user_agent or is_browser(user_agent)):
        return
    try:
        headers = {
            'Content-Type': 'application/json',
            'X-Forwarded-HWID': client_hwid or '',
            'X-Forwarded-Device-OS': client_os or '',
            'X-Forwarded-Ver-OS': client_os_ver or '',
            'X-Forwarded-Device-Model': client_model or '',
            'X-Forwarded-User-Agent': user_agent or '',
            'X-Forwarded-For': client_ip or '',
        }
        body = json.dumps({'response_size': response_size}).encode('utf-8')
        async with httpx.AsyncClient(timeout=5.0, **_api_proxy_kwargs()) as c:
            await c.post(f"{API_BASE_URL}/api/sub/{uuid}/log-device", headers=headers, content=body)
    except Exception as e:
        logger.debug(f"Не удалось отправить log-device для {uuid}: {e}")


# Загружаем переменные окружения из .env
load_dotenv()


def _resolve_log_level(name: str) -> int:
    level = getattr(logging, (name or "INFO").strip().upper(), None)
    return level if isinstance(level, int) else logging.INFO


LOG_LEVEL_NAME = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
LOG_LEVEL = _resolve_log_level(LOG_LEVEL_NAME)
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logging.getLogger().setLevel(LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)

# Версия SUBPAGE. Отдаётся в заголовке X-Subpage-Version на GET/HEAD /.
SUBPAGE_VERSION = "1.7.6"

# Конфигурация из .env (загружаем сразу для использования в lifespan и middleware)
API_BASE_URL = os.getenv("API_BASE_URL", "https://example.com").rstrip('/')
API_TIMEOUT = float(os.getenv("API_TIMEOUT", "20"))  # Таймаут запроса к xuiweb (сек), xuiweb может отвечать до 15+ сек

# Прокси только для запросов к API_BASE_URL (xuiweb).
# Если сабка не достучаться до API напрямую — HTTP или SOCKS5.
# Пусто — напрямую. Формат: http://REDACTED@host:8080 или socks5://user:pass@host:1080
API_PROXY = (os.getenv("API_PROXY") or "").strip() or None


def _api_proxy_kwargs() -> dict:
    return {"proxy": API_PROXY} if API_PROXY else {}


def _mask_proxy_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "?"
        port = f":{parsed.port}" if parsed.port else ""
        auth = f"{parsed.username}:***@" if parsed.username else ""
        return f"{parsed.scheme}://{auth}{host}{port}"
    except Exception:
        return "***"

# Подгружать ли настройки subpage из веб-админки бота при старте
# (через xuiweb endpoint /api/settings/info). Если false — работаем
# строго по этому .env, в сеть на старте не ходим.
API_CUSTOM_SETTINGS = os.getenv("API_CUSTOM_SETTINGS", "false").lower() in ("true", "1", "yes", "on")

# Как часто (в секундах) subpage-воркеры перечитывают конфиг из веб-админки
# (через xuiweb /api/settings/info) без рестарта. Работает только при
# API_CUSTOM_SETTINGS=true. 0 или отрицательное — отключить периодический опрос
# (тянем конфиг только один раз на старте). Значения <5с поднимаются до 5с,
# чтобы не долбить xuiweb слишком часто.
try:
    REMOTE_CFG_REFRESH_SEC = int(os.getenv("REMOTE_CFG_REFRESH_SEC", "30"))
except ValueError:
    REMOTE_CFG_REFRESH_SEC = 30
if 0 < REMOTE_CFG_REFRESH_SEC < 5:
    REMOTE_CFG_REFRESH_SEC = 5

PROJECT_NAME = os.getenv("PROJECT_NAME", "VPN")
SUPPORT_URL = os.getenv("SUPPORT_URL", "")
WEBSITE_URL = os.getenv("WEBSITE_URL", "")
ANNOUNCE_TEXT = os.getenv("ANNOUNCE_TEXT", "")

APP_PROFILE_KEYS: tuple[str, ...] = ('happ', 'incy', 'v2raytun')


def _env_app_profile() -> dict[str, Any]:
    support = (os.getenv("SUPPORT_URL", "") or "").strip()
    try:
        hours = int(os.getenv("UPDATE_INTERVAL_HOURS", "1") or 1)
    except (TypeError, ValueError):
        hours = 1
    return {
        'profile_title': (os.getenv("PROJECT_NAME", "VPN") or "VPN").strip(),
        'support_url': support,
        'profile_web_page_url': (os.getenv("WEBSITE_URL", "") or "").strip(),
        'announce_url': support,
        'announce': (os.getenv("ANNOUNCE_TEXT", "") or "").strip(),
        'update_interval_hours': max(1, min(hours, 24)),
    }


_env_app_profile = _env_app_profile()
APP_PROFILES: dict[str, dict[str, Any]] = {
    key: dict(_env_app_profile) for key in APP_PROFILE_KEYS
}
APP_SENDS_ANNOUNCE_URL = frozenset({'incy', 'v2raytun'})
APP_SENDS_WEB_PAGE_URL = frozenset({'happ', 'incy'})

# Настройки Redis из .env
USE_REDIS = os.getenv("USE_REDIS", "false").lower() in ("true", "1", "yes", "on")
USE_SETTINGS_REDIS = os.getenv("USE_SETTINGS_REDIS", "false").lower() in ("true", "1", "yes", "on")
REDIS_HOST = os.getenv("REDIS_HOST", "REDACTED_CONFIG_VALUE")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", None) or None
REDIS_CACHE_TTL = int(os.getenv("REDIS_CACHE_TTL", "300"))  # 5 минут по умолчанию

# Настройки защиты
ENABLE_SECURITY = os.getenv("ENABLE_SECURITY", "false").lower() in ("true", "1", "yes", "on")

# Принудительно использовать https для URL подписки (копирование, авто-добавление, QR).
# Полезно когда reverse proxy не передаёт X-Forwarded-Proto.
SUBSCRIPTION_FORCE_HTTPS = os.getenv("SUBSCRIPTION_FORCE_HTTPS", "false").lower() in ("true", "1", "yes", "on")

# Требовать HWID от VPN-клиентов. Если true — клиент без X-HWID получает заглушку.
# Браузеры не затрагиваются (они никогда не шлют HWID).
REQUIRE_HWID = os.getenv("REQUIRE_HWID", "false").lower() in ("true", "1", "yes", "on")
# Фильтр по [PC]/[MOBILE]/… во fragment: .env, либо переопределение из админки при API_CUSTOM_SETTINGS=true
PLATFORM_FILTER_ENABLED = os.getenv("PLATFORM_FILTER_ENABLED", "false").lower() in (
    "true", "1", "yes", "on"
)

# Прокси для запросов к check.happ.su (отправка подписки на TV).
# Если задан — /sendtv/<uid> идёт через прокси. Если пуст — напрямую.
# Формат: http://REDACTED@host:port или socks5://user:pass@host:port
HAPP_TV_PROXY = (os.getenv("HAPP_TV_PROXY") or "").strip() or None

# Белый список VPN-приложений по User-Agent (подстроки, через запятую).
# Если НЕ задан (пустой) — подписку получают все приложения.
# Если задан — подписку получают ТОЛЬКО приложения, чей UA содержит одну из подстрок.
# Браузеры не затрагиваются — они всегда получают веб-страницу.
# Пример: ALLOWED_APP_USER_AGENTS=happ,incy
_allowed_raw = os.getenv("ALLOWED_APP_USER_AGENTS", "").strip()
ALLOWED_APP_USER_AGENTS: list[str] = (
    [p.strip().lower() for p in _allowed_raw.split(",") if p.strip()]
    if _allowed_raw else []
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Инициализация при запуске и очистка при остановке приложения"""
    # Startup
    logger.info("Инициализация приложения...")
    logger.info(f"LOG_LEVEL={LOG_LEVEL_NAME}")

    # Redis и кэш — до загрузки remote-конфига (settings cache читается из Redis)
    try:
        await init_cache_manager(
            use_redis=USE_REDIS,
            use_settings_redis=USE_SETTINGS_REDIS,
            redis_host=REDIS_HOST,
            redis_port=REDIS_PORT,
            redis_db=REDIS_DB,
            redis_password=REDIS_PASSWORD,
            cache_ttl=REDIS_CACHE_TTL,
            settings_cache_ttl=REMOTE_CFG_REFRESH_SEC,
        )
        logger.info(
            f"✅ Кэш: подписки={'вкл' if USE_REDIS else 'выкл'} "
            f"(TTL {REDIS_CACHE_TTL}с), "
            f"настройки={'вкл' if USE_SETTINGS_REDIS else 'выкл'} "
            f"(TTL {REMOTE_CFG_REFRESH_SEC}с)"
        )
    except Exception as e:
        logger.error(f"Ошибка инициализации менеджера кэша: {e}")

    # ── Подгружаем remote-конфиг из веб-админки (через xuiweb) ────────────
    # Делаем это ДО логирования whitelist'а/headers, чтобы лог отражал уже
    # финальное состояние (env + переопределения из админки).
    await _fetch_remote_subpage_config()
    await _fetch_xray_json_client_policy()

    # Периодический опрос конфига без рестарта (hot-reload). Запускаем только
    # если ходим за конфигом (API_CUSTOM_SETTINGS=true) и интервал > 0.
    app.state.remote_cfg_task = None
    if API_CUSTOM_SETTINGS and REMOTE_CFG_REFRESH_SEC > 0:
        app.state.remote_cfg_task = asyncio.create_task(_remote_cfg_refresh_loop())
    elif API_CUSTOM_SETTINGS:
        logger.info("[REMOTE_CFG] REMOTE_CFG_REFRESH_SEC<=0 — периодический опрос отключён, конфиг взят только на старте.")

    logger.info(
        f"[PLATFORM_FILTER] enabled={PLATFORM_FILTER_ENABLED} "
        f"(.env или админка при API_CUSTOM_SETTINGS=true)"
    )
    if ALLOWED_APP_USER_AGENTS:
        logger.info(f"[APP_ALLOWLIST] Подписка только для UA: {ALLOWED_APP_USER_AGENTS}")
    else:
        logger.info("[APP_ALLOWLIST] Не задан — подписку получают все приложения")

    # Логируем кастомные тексты заглушек, если заданы
    if STUB_TEXTS_HWID or STUB_TEXTS_UA or STUB_TEXTS_BLOCKED:
        logger.info(
            f"[STUBS] Кастомные тексты заглушек: "
            f"HWID={len(STUB_TEXTS_HWID)} вариантов, "
            f"UA={len(STUB_TEXTS_UA)} вариантов, "
            f"BLOCKED={len(STUB_TEXTS_BLOCKED)} вариантов"
        )

    # Логируем кастомные заголовки из .env
    if EXTRA_SUBSCRIPTION_HEADERS:
        logger.info(f"[RESP_HEADER] Кастомные заголовки подписки: {len(EXTRA_SUBSCRIPTION_HEADERS)} шт.")
        logger.debug(f"[RESP_HEADER] Имена и значения: {EXTRA_SUBSCRIPTION_HEADERS}")
    else:
        logger.info("[RESP_HEADER] Кастомных заголовков не задано (RESP_HEADER_* в .env не найдено)")

    # Инициализация защиты (rate limiting и IP фильтрация)
    if ENABLE_SECURITY:
        try:
            # Инициализация rate limiter
            await init_rate_limiter(
                redis_host=REDIS_HOST,
                redis_port=REDIS_PORT,
                redis_db=REDIS_DB,
                redis_password=REDIS_PASSWORD
            )
            logger.info("Rate limiter инициализирован")
            
            # Инициализация IP фильтра
            await init_ip_filter(
                redis_host=REDIS_HOST,
                redis_port=REDIS_PORT,
                redis_db=REDIS_DB,
                redis_password=REDIS_PASSWORD
            )
            logger.info("IP фильтр инициализирован")
            
            # Инициализация дебаунсинга
            await init_debounce(
                redis_host=REDIS_HOST,
                redis_port=REDIS_PORT,
                redis_db=REDIS_DB,
                redis_password=REDIS_PASSWORD
            )
            logger.info("Дебаунсинг инициализирован")
        except Exception as e:
            logger.error(f"Ошибка инициализации защиты: {e}")
    
    # Очистка устаревшего кэша
    try:
        await cleanup_cache()
        logger.info("Очистка устаревшего кэша выполнена")
    except Exception as e:
        logger.error(f"Ошибка очистки кэша: {e}")
    
    # HTTP-клиент с connection pooling для запросов к API (xuiweb) и внешним сервисам
    try:
        # 50 параллельных запросов к xuiweb при cache miss
        limits = httpx.Limits(
            max_keepalive_connections=60,
            max_connections=100,
            keepalive_expiry=30.0,
        )
        http_client = httpx.AsyncClient(
            timeout=API_TIMEOUT,
            follow_redirects=False,
            limits=limits,
            **_api_proxy_kwargs(),
        )
        app.state.http_client = http_client
        proxy_note = f", proxy={_mask_proxy_url(API_PROXY)}" if API_PROXY else ""
        logger.info(
            f"✅ HTTP-клиент с connection pooling инициализирован "
            f"(timeout={API_TIMEOUT}с, max_connections=100, keepalive=60{proxy_note})"
        )
    except Exception as e:
        logger.error(f"Ошибка инициализации HTTP-клиента: {e}")
        app.state.http_client = None
    
    logger.info("Приложение запущено")
    yield
    
    # Shutdown
    logger.info("Приложение останавливается...")
    try:
        cfg_task = getattr(app.state, 'remote_cfg_task', None)
        if cfg_task is not None:
            cfg_task.cancel()
            try:
                await cfg_task
            except asyncio.CancelledError:
                pass
    except Exception as e:
        logger.error(f"Ошибка остановки цикла опроса конфига: {e}")
    try:
        if getattr(app.state, 'http_client', None):
            await app.state.http_client.aclose()
            logger.info("HTTP-клиент закрыт")
    except Exception as e:
        logger.error(f"Ошибка закрытия HTTP-клиента: {e}")
    try:
        await close_cache_manager()
    except Exception as e:
        logger.error(f"Ошибка закрытия менеджера кэша: {e}")


app = FastAPI(
    title="Subscription Page",
    description="Отдельный сервер для отображения подписок",
    version=SUBPAGE_VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan
)

# Добавляем middleware для защиты
if ENABLE_SECURITY:
    # IP фильтрация (проверяется первой)
    app.middleware("http")(check_ip_middleware)
    # Rate limiting (проверяется второй)
    app.middleware("http")(rate_limit_middleware)

script_dir = os.path.dirname(os.path.abspath(__file__))

# Монтируем статические файлы
app.mount("/static", StaticFiles(directory=os.path.join(script_dir, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(script_dir, "templates"))
_templates_dir = os.path.join(script_dir, "templates")


def _uses_custom_theme() -> bool:
    return os.getenv("SUBSCRIPTION_THEME", "").lower() == "REDACTED_CONFIG_VALUE_custom"


def resolve_theme_template(regular: str, *, custom: Optional[bool] = None) -> str:
    """При кастомной теме берёт {имя}_custom.html, если файл есть. Иначе обычный шаблон."""
    if custom is None:
        custom = _uses_custom_theme()
    if not custom:
        return regular
    stem, ext = os.path.splitext(regular)
    candidate = regular if stem.endswith("_custom") else f"{stem}_custom{ext}"
    if os.path.isfile(os.path.join(_templates_dir, candidate)):
        return candidate
    return regular

# Ссылки на приложения. Берутся из .env, а если переменная не задана —
# подставляется актуальная ссылка по умолчанию (как в env.example), чтобы
# UI не оказался с «мёртвыми» кнопками после обновления subpage.
# Если же пользователь явно прописал LINK_X= с пустым значением — далее
# в шаблоне сработает `or "#"` и кнопка станет no-op.
LINK_IOS = os.getenv("LINK_IOS", "REDACTED_CONFIG_VALUE")
LINK_IOS_GLOBAL = os.getenv("LINK_IOS_GLOBAL", "REDACTED_CONFIG_VALUE")
LINK_ANDROID = os.getenv("LINK_ANDROID", "REDACTED_CONFIG_VALUE")
LINK_ANDROID_APK = os.getenv("LINK_ANDROID_APK", "REDACTED_CONFIG_VALUE")
BRN_NODE_APK_URL = "https://app.brn-node.org/update/files/BRN-Node-1.4.9-android-arm64.apk"
BRN_NODE_WINDOWS_URL = "https://app.brn-node.org/update/files/BRN-Node-1.4.9-windows-setup.exe"
LINK_WINDOWS = os.getenv("LINK_WINDOWS", "REDACTED_CONFIG_VALUE")
LINK_MAC = os.getenv("LINK_MAC", "REDACTED_CONFIG_VALUE")
LINK_LINUX = os.getenv("LINK_LINUX", "REDACTED_CONFIG_VALUE")
LINK_INCY_IOS = os.getenv("LINK_INCY_IOS", "REDACTED_CONFIG_VALUE")
LINK_INCY_ANDROID = os.getenv("LINK_INCY_ANDROID", "REDACTED_CONFIG_VALUE")
LINK_INCY_ANDROID_APK = os.getenv("LINK_INCY_ANDROID_APK", "REDACTED_CONFIG_VALUE")
LINK_INCY_WINDOWS = os.getenv("LINK_INCY_WINDOWS", "REDACTED_CONFIG_VALUE")
LINK_INCY_MAC = os.getenv("LINK_INCY_MAC", "REDACTED_CONFIG_VALUE")
LINK_INCY_LINUX = os.getenv("LINK_INCY_LINUX", "REDACTED_CONFIG_VALUE")


def _store_link_ok(url: str) -> bool:
    value = (url or '').strip()
    return bool(value) and value != '#'


def _happ_has_store_links() -> bool:
    return any(_store_link_ok(x) for x in (
        LINK_IOS, LINK_IOS_GLOBAL, LINK_ANDROID, LINK_ANDROID_APK,
        LINK_WINDOWS, LINK_MAC, LINK_LINUX,
    ))


def _incy_has_store_links() -> bool:
    return any(_store_link_ok(x) for x in (
        LINK_INCY_IOS, LINK_INCY_ANDROID, LINK_INCY_ANDROID_APK,
        LINK_INCY_WINDOWS, LINK_INCY_MAC, LINK_INCY_LINUX,
    ))


# Настройки интерфейса
ENABLE_COPY_KEYS = os.getenv("ENABLE_COPY_KEYS", "false").lower() in ("true", "1", "yes", "on")

# Интервал автоматического обновления подписки (в часах)
try:
    UPDATE_INTERVAL_HOURS = int(os.getenv("UPDATE_INTERVAL_HOURS", "6"))
    if UPDATE_INTERVAL_HOURS < 1:
        UPDATE_INTERVAL_HOURS = 6
except (ValueError, TypeError):
    UPDATE_INTERVAL_HOURS = 6

# Кастомные HTTP-заголовки ответа подписки.
# Любая переменная окружения с префиксом RESP_HEADER_ становится заголовком.
# Правило: имя после префикса → lowercase, подчёркивания → дефисы.
# ВАЖНО: имена переменных .env не могут содержать дефисы — пишите подчёркивания.
# Пример: RESP_HEADER_providerid=ABC      →  providerid: ABC
#         RESP_HEADER_hide_settings=1     →  hide-settings: 1
def _load_extra_headers() -> dict:
    prefix = "RESP_HEADER_"
    result = {}
    for key, value in os.environ.items():
        if key.startswith(prefix):
            raw = key[len(prefix):]
            header_name = raw.lower().replace('_', '-').strip('-')
            if header_name and value:
                result[header_name] = value
    return result

EXTRA_SUBSCRIPTION_HEADERS: list[tuple[str, str]] = list(_load_extra_headers().items())


# ─────────────────────────────────────────────────────────────────────────
# Remote-конфиг: подгружаем настройки из веб-админки бота через xuiweb.
# ─────────────────────────────────────────────────────────────────────────
# Зачем: чтобы менять PROJECT_NAME/SUPPORT_URL/ссылки/RESP_HEADER_* и т.п.
# из веб-админки, не правя .env и не рестартуя контейнер subpage руками.
#
# Стратегия (как договорились с владельцем):
#   • запрос при старте (lifespan) + периодический фоновый опрос каждые
#     REMOTE_CFG_REFRESH_SEC секунд (hot-reload без рестарта);
#   • при USE_SETTINGS_REDIS=true конфиг кэшируется в Redis (общий для всех
#     воркеров): пока TTL жив — читаем из Redis, в xuiweb не ходим;
#   • при USE_SETTINGS_REDIS=false каждый воркер опрашивает xuiweb сам
#     (pull-модель, in-memory на процесс);
#   • переприменяем только при реальном изменении конфига (сравниваем хэш);
#   • на каждое поле: API в приоритете, если значение пустое или API упал —
#     остаётся то, что уже взято из .env (фолбэк), кроме headers см. ниже;
#   • если в subpage_config задан непустой блок headers — в ответе подписки
#     используются ТОЛЬКО эти заголовки (RESP_HEADER_* из .env не мержатся).
#
# Заглушки (HWID/UA): админ задаёт список фраз, мы для каждого блок-сценария
# выбираем случайную и упаковываем в безопасный vless-URI с фрагментом.
# Если списки пустые — используется единая дефолтная фраза «Приложение не
# поддерживается» (как сейчас в коде).
# ─────────────────────────────────────────────────────────────────────────

# Списки кастомных текстов заглушек. Заполняются из remote-конфига, иначе пусто.
# Один источник истины с админкой (settings.subpage_config.stubs), но разная
# подача: subpage отдаёт ОДНУ случайную фразу (формат — base64-vless),
# xuiweb отдаёт ВЕСЬ список как массив ссылок (формат — JSON подписки).
STUB_TEXTS_HWID:    list[str] = []
STUB_TEXTS_UA:      list[str] = []
STUB_TEXTS_BLOCKED: list[str] = []

# Дефолтные фразы для каждого reason. Используются когда списки в админке пусты.
_STUB_DEFAULTS = {
    'hwid':    'Приложение не поддерживается',
    'ua':      'Приложение не поддерживается',
    'blocked': 'Вы были заблокированы',
}


def apply_subpage_placeholders(text: str, user: dict, uuid: str | None = None) -> str:
    """Подстановка [Email], [TelegramID], [UUID], [REGTYPE], [MagicToken], [RMID].

    [MagicToken] приходит из xuiweb в объекте user (поле magicToken).
    [RMID] — users.remnawave_user_id из xuiweb (поле rmid).
    """
    if not text:
        return ''
    email = str(user.get('email') or '').strip()
    tg = user.get('telegramId')
    if tg is None:
        tg = user.get('telegram_id')
    tg_str = str(tg).strip() if tg is not None and str(tg).strip() else ''
    client_uuid = str(uuid or user.get('shortUuid') or '').strip()
    reg_type = str(user.get('regType') or '').strip()
    if not reg_type:
        raw_reg = user.get('registration_type')
        reg_type = 'SITE' if str(raw_reg or '').strip().lower() == 'site' else 'TG'
    magic_token = str(user.get('magicToken') or '').strip()
    rmid = user.get('rmid')
    if rmid is None:
        rmid = user.get('remnawaveUserId')
    rmid_str = str(rmid).strip() if rmid is not None and str(rmid).strip() else ''
    return (
        text.replace('[Email]', email)
        .replace('[TelegramID]', tg_str)
        .replace('[UUID]', client_uuid)
        .replace('[REGTYPE]', reg_type)
        .replace('[MagicToken]', magic_token)
        .replace('[RMID]', rmid_str)
    )


def _decode_subpage_text_escapes(text: str) -> str:
    """Текст из админки/JSON: ``\\n`` → перенос строки (для announce и кастомных заголовков)."""
    if not text:
        return ''
    return (
        text.replace('\\r\\n', '\n')
        .replace('\\n', '\n')
        .replace('\\r', '\n')
    )


def resolve_subpage_text(text: str, user: dict, uuid: str | None = None) -> str:
    """Плейсхолдеры + escape-последовательности для отображаемого текста."""
    return _decode_subpage_text_escapes(apply_subpage_placeholders(text, user, uuid))


def detect_subscription_app(user_agent: str) -> str:
    """Определяет профиль заголовков по User-Agent. Неизвестный UA → Happ."""
    ua = (user_agent or '').lower()
    if 'incy' in ua:
        return 'incy'
    if 'v2raytun' in ua:
        return 'v2raytun'
    if 'happ' in ua:
        return 'happ'
    return 'happ'


def _merged_app_profile(app_key: str) -> dict[str, Any]:
    """Профиль приложения с fallback пустых полей на Happ."""
    base = APP_PROFILES.get('happ') or {}
    app = APP_PROFILES.get(app_key) or {}

    def _pick(field: str, default: str = '') -> str:
        value = str(app.get(field) or '').strip()
        if value:
            return value
        return str(base.get(field) or default).strip()

    try:
        interval = int(app.get('update_interval_hours') or 0)
    except (TypeError, ValueError):
        interval = 0
    if interval < 1:
        try:
            interval = int(base.get('update_interval_hours') or 1)
        except (TypeError, ValueError):
            interval = 1
    interval = max(1, min(interval, 24))

    return {
        'profile_title': _pick('profile_title'),
        'support_url': _pick('support_url'),
        'profile_web_page_url': _pick('profile_web_page_url'),
        'announce_url': _pick('announce_url'),
        'announce': _pick('announce'),
        'update_interval_hours': interval,
    }


def _sync_legacy_globals_from_happ(happ: dict[str, Any]) -> None:
    global PROJECT_NAME, SUPPORT_URL, WEBSITE_URL, ANNOUNCE_TEXT, UPDATE_INTERVAL_HOURS
    if not isinstance(happ, dict):
        return
    if happ.get('profile_title'):
        PROJECT_NAME = str(happ['profile_title'])
    if happ.get('support_url') is not None:
        SUPPORT_URL = str(happ.get('support_url') or '')
    if happ.get('profile_web_page_url') is not None:
        WEBSITE_URL = str(happ.get('profile_web_page_url') or '')
    if happ.get('announce') is not None:
        ANNOUNCE_TEXT = str(happ.get('announce') or '')
    try:
        hours = int(happ.get('update_interval_hours') or UPDATE_INTERVAL_HOURS)
        UPDATE_INTERVAL_HOURS = max(1, min(hours, 24))
    except (TypeError, ValueError):
        pass


def resolve_subpage_url(url: str, user: dict | None, uuid: str | None = None) -> str:
    """Плейсхолдеры ([UUID]/[TelegramID]/[Email]/[REGTYPE]/[MagicToken]/[RMID]) в SUPPORT_URL/WEBSITE_URL.

    [MagicToken] берётся из user.magicToken, [RMID] — из user.rmid (xuiweb /api/sub/{uuid}).
    Если токена нет, а URL его требует — возвращаем пустую строку.
    """
    if not url:
        return url
    user = user or {}
    if '[MagicToken]' in url and not str(user.get('magicToken') or '').strip():
        return ''
    return apply_subpage_placeholders(url, user, uuid)


def _build_unsupported_link(text: str, default: str = 'Приложение не поддерживается') -> str:
    """Собирает безопасную vless-заглушку с заданным текстом во fragment.

    Telegram/VPN-приложения парсят фрагмент как «имя профиля» и показывают его
    пользователю. Внутри — фейковый IP/UUID, чтобы соединение никогда не
    встало.
    """
    safe = (text or default).strip() or default
    return (
        'REDACTED_SUBSCRIPTION_URI'
        '?security=none&type=tcp#' + quote(safe, safe='')
    )


def pick_unsupported_stub_b64(reason: str) -> str:
    """Возвращает base64-закодированную подписку-заглушку для одной из ситуаций:
    `reason` ∈ {'hwid', 'ua', 'blocked'}. Все заданные фразы отдаются списком
    (каждая — отдельная vless-заглушка, до 10 шт.), как в JSON-подписке xuiweb.
    Если список пуст — используется дефолтная фраза.
    """
    pools = {
        'hwid':    STUB_TEXTS_HWID,
        'ua':      STUB_TEXTS_UA,
        'blocked': STUB_TEXTS_BLOCKED,
    }
    default = _STUB_DEFAULTS.get(reason, 'Приложение не поддерживается')
    pool = [str(t).strip() for t in (pools.get(reason) or []) if str(t).strip()]
    texts = pool[:10] if pool else [default]
    links = [_build_unsupported_link(t, default=default) for t in texts]
    payload = '\n'.join(links)
    return base64.b64encode(payload.encode('utf-8')).decode('utf-8')


def _parse_subscription_headers(raw) -> list[tuple[str, str]]:
    """Список (имя, значение) из cfg.headers: list[{name,value}] или legacy dict."""
    out: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            name = ''
            value = ''
            if isinstance(item, dict):
                name = str(item.get('name') or item.get('k') or '').strip().lower().replace('_', '-').strip('-')
                value = str(item.get('value') if item.get('value') is not None else item.get('v') or '').strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                name = str(item[0] or '').strip().lower().replace('_', '-').strip('-')
                value = str(item[1] or '').strip()
            if name and value:
                out.append((name, value))
    elif isinstance(raw, dict):
        for raw_name, raw_value in raw.items():
            name = str(raw_name or '').strip().lower().replace('_', '-').strip('-')
            value = str(raw_value or '').strip()
            if name and value:
                out.append((name, value))
    return out


def _apply_remote_subpage_config(cfg: dict) -> None:
    """Перезаписывает наши module-level переменные значениями из cfg.

    Поля main — только если значение непустое, иначе остаётся .env.
    Ссылки (links) — если ключ есть в cfg, пишем даже пустую строку:
    пустое поле в админке скрывает кнопку и само приложение.
    """
    global PROJECT_NAME, SUPPORT_URL, WEBSITE_URL, ANNOUNCE_TEXT
    global ENABLE_COPY_KEYS, UPDATE_INTERVAL_HOURS, REQUIRE_HWID, PLATFORM_FILTER_ENABLED
    global ALLOWED_APP_USER_AGENTS
    global LINK_IOS, LINK_IOS_GLOBAL, LINK_ANDROID, LINK_ANDROID_APK
    global LINK_WINDOWS, LINK_MAC, LINK_LINUX
    global LINK_INCY_IOS, LINK_INCY_ANDROID, LINK_INCY_ANDROID_APK
    global LINK_INCY_WINDOWS, LINK_INCY_MAC, LINK_INCY_LINUX
    global EXTRA_SUBSCRIPTION_HEADERS, STUB_TEXTS_HWID, STUB_TEXTS_UA, STUB_TEXTS_BLOCKED
    global APP_PROFILES

    main = (cfg or {}).get('main') or {}
    links = (cfg or {}).get('links') or {}
    headers = (cfg or {}).get('headers') or {}
    stubs = (cfg or {}).get('stubs') or {}
    apps_cfg = (cfg or {}).get('apps') if isinstance((cfg or {}).get('apps'), dict) else {}

    def _str(v): return str(v).strip() if v not in (None, '') else ''
    def _override_str(name, current):
        v = _str(main.get(name))
        return v if v else current

    if apps_cfg:
        for app_key in APP_PROFILE_KEYS:
            raw_prof = apps_cfg.get(app_key)
            if isinstance(raw_prof, dict):
                APP_PROFILES[app_key] = {
                    'profile_title': _str(raw_prof.get('profile_title')),
                    'support_url': _str(raw_prof.get('support_url')),
                    'profile_web_page_url': _str(raw_prof.get('profile_web_page_url')),
                    'announce_url': _str(raw_prof.get('announce_url')),
                    'announce': _str(raw_prof.get('announce')),
                    'update_interval_hours': raw_prof.get('update_interval_hours'),
                }
        _sync_legacy_globals_from_happ(APP_PROFILES.get('happ') or {})
    else:
        PROJECT_NAME   = _override_str('PROJECT_NAME',   PROJECT_NAME)
        SUPPORT_URL    = _override_str('SUPPORT_URL',    SUPPORT_URL)
        WEBSITE_URL    = _override_str('WEBSITE_URL',    WEBSITE_URL)
        ANNOUNCE_TEXT  = _override_str('ANNOUNCE_TEXT',  ANNOUNCE_TEXT)
        legacy = {
            'profile_title': PROJECT_NAME,
            'support_url': SUPPORT_URL,
            'profile_web_page_url': WEBSITE_URL,
            'announce_url': SUPPORT_URL,
            'announce': ANNOUNCE_TEXT,
            'update_interval_hours': UPDATE_INTERVAL_HOURS,
        }
        for app_key in APP_PROFILE_KEYS:
            APP_PROFILES[app_key] = dict(legacy)

    if 'ENABLE_COPY_KEYS' in main:
        ENABLE_COPY_KEYS = bool(main.get('ENABLE_COPY_KEYS'))
    if 'REQUIRE_HWID' in main:
        REQUIRE_HWID = bool(main.get('REQUIRE_HWID'))
    if 'PLATFORM_FILTER_ENABLED' in main:
        PLATFORM_FILTER_ENABLED = bool(main.get('PLATFORM_FILTER_ENABLED'))

    try:
        if not apps_cfg:
            hours = int(main.get('UPDATE_INTERVAL_HOURS') or 0)
            if hours >= 1:
                UPDATE_INTERVAL_HOURS = hours
    except (ValueError, TypeError):
        pass

    # SUBSCRIPTION_THEME читается через os.getenv() при каждом запросе,
    # поэтому переопределяем через os.environ — иначе изменение не подхватится.
    theme = _str(main.get('SUBSCRIPTION_THEME'))
    if theme == 'happcrypt':
        theme = 'REDACTED_CONFIG_VALUE'
    if theme:
        os.environ['SUBSCRIPTION_THEME'] = theme

    ua_list = main.get('ALLOWED_APP_USER_AGENTS')
    if isinstance(ua_list, list) and ua_list:
        ALLOWED_APP_USER_AGENTS = [str(x).strip().lower() for x in ua_list if str(x).strip()]
    elif isinstance(ua_list, str) and ua_list.strip():
        ALLOWED_APP_USER_AGENTS = [p.strip().lower() for p in ua_list.split(',') if p.strip()]

    # Ссылки из админки перекрывают .env целиком, включая пустые:
    # пустое поле = не показывать кнопку/приложение.
    if isinstance(links, dict):
        for var_name in (
            'LINK_IOS', 'LINK_IOS_GLOBAL', 'LINK_ANDROID', 'LINK_ANDROID_APK',
            'LINK_WINDOWS', 'LINK_MAC', 'LINK_LINUX',
            'LINK_INCY_IOS', 'LINK_INCY_ANDROID', 'LINK_INCY_ANDROID_APK',
            'LINK_INCY_WINDOWS', 'LINK_INCY_MAC', 'LINK_INCY_LINUX',
        ):
            if var_name in links:
                globals()[var_name] = _str(links.get(var_name))

    # HTTP-заголовки ответа подписки: только из админки (без слияния с .env).
    parsed_headers = _parse_subscription_headers(headers)
    if parsed_headers:
        EXTRA_SUBSCRIPTION_HEADERS = parsed_headers

    # Заглушки. BLOCKED тоже забираем — здесь, в subpage, она используется в
    # /sub/{uuid} когда xuiweb отдал данные с userStatus=BLOCKED/DISABLED.
    # В отличие от xuiweb (массив ссылок в JSON), subpage берёт ОДНУ случайную
    # фразу и отдаёт её base64-vless-стрингой.
    h = stubs.get('HWID') if isinstance(stubs, dict) else None
    u = stubs.get('UA') if isinstance(stubs, dict) else None
    b = stubs.get('BLOCKED') if isinstance(stubs, dict) else None
    if isinstance(h, list):
        STUB_TEXTS_HWID = [str(x).strip() for x in h if str(x).strip()]
    if isinstance(u, list):
        STUB_TEXTS_UA = [str(x).strip() for x in u if str(x).strip()]
    if isinstance(b, list):
        STUB_TEXTS_BLOCKED = [str(x).strip() for x in b if str(x).strip()]


# Хэш последнего успешно применённого remote-конфига. Позволяет при
# периодическом опросе (см. _remote_cfg_refresh_loop) не переприменять и не
# логировать одно и то же по кругу — трогаем глобалы только когда админ реально
# что-то поменял в веб-админке.
_last_remote_cfg_hash: str | None = None
_last_xray_policy_hash: str | None = None

# Политика выдачи xrayConfig (подтягивается из xuiweb, без рестарта subpage).
_xray_json_client_policy: dict = {
    'mode': 'apps',
    'markers': ['happ', 'incy', 'v2raytun'],
    'ua_rules': '',
}


def _evaluate_xray_json_client_ua(user_agent: str) -> bool:
    """Ожидает ли клиент xrayConfig — для инвалидации кэша subpage."""
    try:
        from xuiweb.balancer.transform import should_give_xray_json
    except ImportError:
        ua_lower = (user_agent or '').lower()
        return any(marker in ua_lower for marker in ('happ', 'incy', 'v2raytun'))

    policy = _xray_json_client_policy
    return should_give_xray_json(
        user_agent,
        mode=str(policy.get('mode') or 'apps'),
        allowed_markers=tuple(policy.get('markers') or ()),
        ua_rules=policy.get('ua_rules') or '',
        is_browser_fn=is_browser,
    )


def _hash_json_payload(data: Any) -> str | None:
    """MD5-хэш JSON-сериализуемого объекта для сравнения версий конфига."""
    try:
        return hashlib.md5(
            json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
    except Exception:
        return None


def _apply_remote_cfg_from_cache(cfg: dict, cfg_hash: str | None, quiet: bool) -> bool:
    """Применить remote-конфиг, если хэш изменился. True — применили."""
    global _last_remote_cfg_hash
    if cfg_hash is not None and cfg_hash == _last_remote_cfg_hash:
        logger.debug("[REMOTE_CFG] Конфиг не изменился — пропускаем переприменение.")
        return False
    _apply_remote_subpage_config(cfg)
    _last_remote_cfg_hash = cfg_hash
    applied_summary = {
        'project': PROJECT_NAME,
        'theme_env': os.getenv('SUBSCRIPTION_THEME', ''),
        'allowed_uas': ALLOWED_APP_USER_AGENTS,
        'require_hwid': REQUIRE_HWID,
        'links_overridden': sum(1 for k in (cfg.get('links') or {}).values() if str(k).strip()),
        'headers_overridden': len(_parse_subscription_headers(cfg.get('headers'))),
        'stubs_hwid': len(STUB_TEXTS_HWID),
        'stubs_ua': len(STUB_TEXTS_UA),
        'stubs_blocked': len(STUB_TEXTS_BLOCKED),
    }
    logger.info(f"[REMOTE_CFG] ✅ Применён remote-конфиг: {applied_summary}")
    return True


async def _apply_xray_policy_from_cache(cached: dict, quiet: bool) -> bool:
    """Применить xray policy из Redis. True — если состояние обновлено."""
    global _xray_json_client_policy, _last_xray_policy_hash
    policy_hash = cached.get('hash')
    if policy_hash is not None and policy_hash == _last_xray_policy_hash:
        logger.debug("[XRAY_JSON_POLICY] Политика не изменилась (Redis).")
        return False
    _xray_json_client_policy = {
        'mode': (cached.get('mode') or 'apps').strip().lower(),
        'markers': list(cached.get('markers') or []),
        'ua_rules': (cached.get('ua_rules') or '').strip(),
    }
    _last_xray_policy_hash = policy_hash
    (logger.debug if quiet else logger.info)(
        f"[XRAY_JSON_POLICY] из Redis: mode={_xray_json_client_policy['mode']}, "
        f"markers={_xray_json_client_policy['markers']}, "
        f"rules={len(_xray_json_client_policy['ua_rules'].splitlines())} строк"
    )
    return True


async def _fetch_xray_json_client_policy(quiet: bool = False) -> None:
    """Подтягивает режим/правила UA для JSON-подписки из xuiweb."""
    global _xray_json_client_policy, _last_xray_policy_hash

    got_lock = False
    try:
        if USE_SETTINGS_REDIS:
            cached = await get_xray_policy_cache()
            if cached:
                _apply_xray_policy_from_cache(cached, quiet)
                return

            got_lock = await try_acquire_settings_lock("xray_policy")
            if not got_lock:
                cached = await wait_for_xray_policy_cache()
                if cached:
                    _apply_xray_policy_from_cache(cached, quiet)
                    return
                if quiet:
                    logger.debug(
                        "[XRAY_JSON_POLICY] Другой воркер обновляет политику — пропуск цикла"
                    )
                    return
            else:
                cached = await get_xray_policy_cache()
                if cached:
                    _apply_xray_policy_from_cache(cached, quiet)
                    return

        url = f"{API_BASE_URL}/api/settings/xray-json-client-policy"
        async with httpx.AsyncClient(timeout=5.0, **_api_proxy_kwargs()) as client:
            resp = await client.get(url)
        if resp.status_code == 404:
            (logger.debug if quiet else logger.info)(
                f"[XRAY_JSON_POLICY] {url} недоступен — используем дефолт apps/happ+incy+v2raytun."
            )
            return
        if resp.status_code != 200:
            logger.warning(f"[XRAY_JSON_POLICY] GET {url} вернул HTTP {resp.status_code}")
            return
        data = resp.json() or {}
        policy = {
            'mode': (data.get('mode') or 'apps').strip().lower(),
            'markers': list(data.get('markers') or []),
            'ua_rules': (data.get('ua_rules') or '').strip(),
        }
        policy_hash = _hash_json_payload(policy)
        if policy_hash is not None and policy_hash == _last_xray_policy_hash:
            logger.debug("[XRAY_JSON_POLICY] Политика не изменилась.")
            if USE_SETTINGS_REDIS and policy_hash is not None:
                await save_xray_policy_cache(policy, policy_hash)
            return
        _xray_json_client_policy = policy
        _last_xray_policy_hash = policy_hash
        if USE_SETTINGS_REDIS and policy_hash is not None:
            await save_xray_policy_cache(policy, policy_hash)
            logger.debug("[XRAY_JSON_POLICY] Политика сохранена в Redis")
        (logger.debug if quiet else logger.info)(
            f"[XRAY_JSON_POLICY] mode={_xray_json_client_policy['mode']}, "
            f"markers={_xray_json_client_policy['markers']}, "
            f"rules={len(_xray_json_client_policy['ua_rules'].splitlines())} строк"
        )
    except (httpx.RequestError, asyncio.TimeoutError) as e:
        logger.warning(f"[XRAY_JSON_POLICY] Не удалось получить политику ({type(e).__name__}: {e})")
    except Exception as e:
        logger.error(f"[XRAY_JSON_POLICY] Неожиданная ошибка: {e}", exc_info=True)
    finally:
        if got_lock:
            await release_settings_lock("xray_policy")


async def _fetch_remote_subpage_config(quiet: bool = False) -> None:
    """Тянет {API_BASE_URL}/api/settings/info и применяет к module-level переменным.

    Решение «ходить за конфигом или нет» принимаем здесь, в subpage,
    на основании флага API_CUSTOM_SETTINGS из .env. xuiweb всегда отдаёт
    текущий конфиг (если он сохранён в админке), без своих собственных
    тумблеров — это упрощает архитектуру и избавляет от двойного контроля.

    Тихий путь: любая ошибка/таймаут/404 — просто работаем по .env. Логируем
    INFO/WARNING, но падать на этом нельзя (subpage важнее всего, чтобы он
    отдавал подписки даже если бот лежит).

    quiet=True используется фоновым опросом: понижает уровень «рутинных»
    сообщений до DEBUG, чтобы не спамить логи каждые N секунд. Реальное
    изменение конфига логируется на INFO в любом случае.
    """
    global _last_remote_cfg_hash

    if not API_CUSTOM_SETTINGS:
        if quiet:
            logger.debug("[REMOTE_CFG] API_CUSTOM_SETTINGS=false — конфиг из веб-админки не запрашиваем, работаем по .env.")
        else:
            logger.info("[REMOTE_CFG] API_CUSTOM_SETTINGS=false — конфиг из веб-админки не запрашиваем, работаем по .env.")
        return

    if USE_SETTINGS_REDIS:
        cached = await get_remote_cfg_cache()
        if cached:
            cfg = cached.get('cfg') or {}
            cfg_hash = cached.get('hash')
            if isinstance(cfg, dict):
                _apply_remote_cfg_from_cache(cfg, cfg_hash, quiet)
                return

    got_lock = False
    try:
        if USE_SETTINGS_REDIS:
            got_lock = await try_acquire_settings_lock("remote_cfg")
            if not got_lock:
                cached = await wait_for_remote_cfg_cache()
                if cached:
                    cfg = cached.get('cfg') or {}
                    cfg_hash = cached.get('hash')
                    if isinstance(cfg, dict):
                        _apply_remote_cfg_from_cache(cfg, cfg_hash, quiet)
                    return
                if quiet:
                    logger.debug(
                        "[REMOTE_CFG] Другой воркер обновляет конфиг — пропуск цикла"
                    )
                    return
            else:
                cached = await get_remote_cfg_cache()
                if cached:
                    cfg = cached.get('cfg') or {}
                    cfg_hash = cached.get('hash')
                    if isinstance(cfg, dict):
                        _apply_remote_cfg_from_cache(cfg, cfg_hash, quiet)
                    return

        url = f"{API_BASE_URL}/api/settings/info"
        async with httpx.AsyncClient(timeout=5.0, **_api_proxy_kwargs()) as client:
            resp = await client.get(url)
        if resp.status_code == 404:
            (logger.debug if quiet else logger.info)(
                f"[REMOTE_CFG] {url} вернул 404 — endpoint недоступен или конфиг ещё не сохранён в админке. Используем .env."
            )
            return
        if resp.status_code != 200:
            logger.warning(f"[REMOTE_CFG] GET {url} вернул HTTP {resp.status_code}; используем .env.")
            return
        data = resp.json() or {}
        cfg = data.get('cfg') or data
        if not isinstance(cfg, dict):
            logger.warning("[REMOTE_CFG] cfg не dict — используем .env.")
            return

        cfg_hash = _hash_json_payload(cfg)
        if cfg_hash is not None and cfg_hash == _last_remote_cfg_hash:
            logger.debug("[REMOTE_CFG] Конфиг не изменился — пропускаем переприменение.")
            if USE_SETTINGS_REDIS and cfg_hash is not None:
                await save_remote_cfg_cache(cfg, cfg_hash)
            return

        _apply_remote_cfg_from_cache(cfg, cfg_hash, quiet)
        if USE_SETTINGS_REDIS and cfg_hash is not None:
            await save_remote_cfg_cache(cfg, cfg_hash)
            logger.debug("[REMOTE_CFG] Конфиг сохранён в Redis")
    except (httpx.RequestError, asyncio.TimeoutError) as e:
        logger.warning(f"[REMOTE_CFG] Не удалось получить конфиг ({type(e).__name__}: {e}); используем .env.")
    except Exception as e:
        logger.error(f"[REMOTE_CFG] Неожиданная ошибка: {e}", exc_info=True)
    finally:
        if got_lock:
            await release_settings_lock("remote_cfg")


async def _remote_cfg_refresh_loop() -> None:
    """Фоновый цикл: каждые REMOTE_CFG_REFRESH_SEC секунд перечитывает конфиг.

    При USE_SETTINGS_REDIS=true воркеры читают из Redis (без лишних запросов в xuiweb).
    При USE_SETTINGS_REDIS=false каждый воркер опрашивает xuiweb самостоятельно.
    """
    mode = "Redis" if USE_SETTINGS_REDIS else "pull (in-memory)"
    logger.info(
        f"[REMOTE_CFG] Периодический опрос конфига: каждые {REMOTE_CFG_REFRESH_SEC}с ({mode})."
    )
    while True:
        try:
            await asyncio.sleep(REMOTE_CFG_REFRESH_SEC)
            await _fetch_remote_subpage_config(quiet=True)
            await _fetch_xray_json_client_policy(quiet=True)
        except asyncio.CancelledError:
            logger.info("[REMOTE_CFG] Периодический опрос конфига остановлен.")
            raise
        except Exception as e:
            # Никогда не даём фоновому циклу упасть — просто ждём следующей итерации.
            logger.warning(f"[REMOTE_CFG] Ошибка в цикле опроса конфига: {type(e).__name__}: {e}")


def _get_forwarded_scheme_host(request: Request) -> tuple[str, str]:
    """Извлекает схему и хост с учётом X-Forwarded-Proto/X-Forwarded-Host/X-Forwarded-Ssl.
    За reverse proxy (nginx) request.url может содержать http вместо https."""
    scheme = request.url.scheme
    host = request.url.netloc
    forwarded_proto = request.headers.get("x-forwarded-proto", "").strip().lower()
    forwarded_ssl = request.headers.get("x-forwarded-ssl", "").strip().lower()
    forwarded_host = request.headers.get("x-forwarded-host", "").strip()
    if forwarded_proto in ("https", "on", "1"):
        scheme = "https"
    elif forwarded_proto == "http":
        scheme = "http"
    elif forwarded_ssl in ("on", "1", "yes", "true"):
        # Некоторые прокси (например старые) передают только X-Forwarded-Ssl
        scheme = "https"
    elif SUBSCRIPTION_FORCE_HTTPS:
        # Если прокси не передаёт заголовки, принудительно https (env SUBSCRIPTION_FORCE_HTTPS=true)
        scheme = "https"
    if forwarded_host:
        host = forwarded_host.split(",")[0].strip()
    return scheme, host


def _qr_png_data_uri(payload: str) -> str:
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("utf-8")


def _get_request_url(request: Request) -> str:
    """Возвращает полный URL запроса с учётом X-Forwarded-Proto/X-Forwarded-Host."""
    scheme, host = _get_forwarded_scheme_host(request)
    url = request.url
    return f"{scheme}://{host}{url.path}" + (f"?{url.query}" if url.query else "")


def is_browser(user_agent: str) -> bool:
    """Определяет, является ли запрос от браузера"""
    if not user_agent:
        return False
    ua_lower = user_agent.lower()

    # Яндекс.Браузер / приложение Яндекса / Алиса работают через WebView, и их UA
    # может содержать подстроку 'happ' (YaApp/YaSearchBrowser и т.п.). Из-за этого
    # страница ошибочно отдавалась как содержимое подписки, а не как HTML-шаблон.
    # Такой UA — всегда браузер.
    yandex_markers = ('yabrowser', 'ya-browser', 'yandex', 'yaapp', 'yasearch')
    if any(m in ua_lower for m in yandex_markers):
        return True

    browser_indicators = ['mozilla', 'chrome', 'safari', 'firefox', 'edge', 'opera', 'msie', 'yabrowser', 'ya-browser']
    app_indicators = [
        'clash',           # Clash, ClashX, Clash for Windows
        'v2ray',          # V2Ray, V2RayN, V2RayNG, V2RayX
        'v2raytun',       # V2RayTun
        'v2rayn',         # V2RayN (Windows)
        'v2rayng',        # V2RayNG (Android)
        'v2box',          # V2Box (iOS)
        'sing-box',       # sing-box
        'shadowrocket',   # ShadowRocket (iOS)
        'happ/',          # Happ — точный маркер клиента (со слэшем: "Happ/1.x"),
                          #        чтобы не ловить подстроку 'happ' в UA браузеров
        'incy',           # INCY
        'hiddify',        # Hiddify, Hiddify Next
        'shadowsocks',    # Shadowsocks
        'nekoray',        # Nekoray
        'nekobox',        # Nekobox
        'mihomo',         # mihomo (Clash fork)
        'clash-verge',    # Clash Verge
        'clash-meta'      # Clash Meta
    ]
    
    # Если есть индикаторы приложений, это не браузер
    if any(indicator in ua_lower for indicator in app_indicators):
        return False
    
    # Если есть индикаторы браузера, это браузер
    return any(indicator in ua_lower for indicator in browser_indicators)


def subscription_not_found_response(request: Request, user_agent: str):
    """Не найден / невалидный UUID / недоступен backend — одинаковый 404 без деталей."""
    if is_browser(user_agent):
        return templates.TemplateResponse(request=request, name="404.html", status_code=404)
    return Response(status_code=404)


def is_xray_json_client_ua(user_agent: str) -> bool:
    """Клиент ожидает xrayConfig — для инвалидации кэша и логов."""
    return _evaluate_xray_json_client_ua(user_agent)


# ── Фильтрация по меткам [PC]/[MOBILE]/[ROUTER]/[TV] и коротким [P]/[M]/[R]/[T] ─
# Текстовые ключи — fragment после #. JSON — remarks и tag outbound'ов.
# Классификация только по X-Device-OS; без заголовка — полный список (все теги в имени
# при включённом фильтре всё равно вырезаются из ответа для чистого имени).
_PLATFORM_TAG_RE = re.compile(r"\[(pc|mobile|router|tv|p|m|r|t)\]", re.IGNORECASE)
_PLATFORM_TAG_CANON = {
    "pc": "pc", "p": "pc",
    "mobile": "mobile", "m": "mobile",
    "router": "router", "r": "router",
    "tv": "tv", "t": "tv",
}
_XRAY_SYSTEM_PROTOCOLS = frozenset(('freedom', 'blackhole', 'dns', 'loopback'))


def classify_platform_from_x_device_os(client_os: str) -> Optional[str]:
    """Возвращает 'pc' | 'mobile' | 'router' | 'tv' или None (все сервера).

    Используем только значение из заголовка X-Device-OS (как в devices.db).
    Пустая строка или нераспознанное значение → None.
    """
    s = (client_os or "").strip().lower()
    if not s:
        return None
    # TV раньше Android (androidtv содержит "android")
    if "androidtv" in s or "android tv" in s or "tvos" in s:
        return "tv"
    if "ipad" in s:
        return "mobile"
    if "ios" in s:
        return "mobile"
    if "android" in s:
        return "mobile"
    if "windows" in s:
        return "pc"
    if "mac" in s or "darwin" in s:
        return "pc"
    if "linux" in s:
        return "pc"
    if any(r in s for r in ("openwrt", "keenetic", "asuswrt", "merlin", "padavan")):
        return "router"
    return None


def _strip_platform_tags(name: str) -> str:
    t = _PLATFORM_TAG_RE.sub("", name or "")
    return re.sub(r"\s{2,}", " ", t).strip()


def filter_subscription_links_by_platform(
    links: list[str],
    platform: Optional[str],
) -> list[str]:
    """Убирает ссылки с неподходящими метками; метки всегда вырезаются из fragment."""
    out: list[str] = []
    for raw in links or []:
        link = (raw or "").strip()
        if not link:
            continue
        if "#" not in link:
            out.append(link)
            continue
        body, frag_enc = link.split("#", 1)
        name = unquote(frag_enc) if frag_enc else ""
        tags = _platform_tags_in(name)
        clean_name = _strip_platform_tags(name)

        if platform is not None and tags and platform not in tags:
            continue

        if clean_name:
            out.append(f"{body}#{quote(clean_name)}")
        else:
            out.append(body)
    return out


def _platform_tags_in(name: str) -> set[str]:
    return {
        _PLATFORM_TAG_CANON.get(m.group(1).lower(), m.group(1).lower())
        for m in _PLATFORM_TAG_RE.finditer(name or "")
    }


def _platform_name_rejected(name: str, platform: Optional[str]) -> bool:
    if platform is None:
        return False
    tags = _platform_tags_in(name)
    return bool(tags) and platform not in tags


def _unique_stripped_tag(tag: str, used: set[str]) -> str:
    base = _strip_platform_tags(tag) or tag
    candidate = base
    n = 2
    while candidate in used:
        candidate = f"{base} {n}"
        n += 1
    used.add(candidate)
    return candidate


def _map_xray_tag(tag: Any, drop: set[str], rename: dict[str, str]) -> Optional[str]:
    if not isinstance(tag, str) or not tag:
        return tag if isinstance(tag, str) else None
    if tag in drop:
        return None
    return rename.get(tag, tag)


def _filter_one_xray_config(cfg: dict, platform: Optional[str]) -> Optional[dict]:
    """Один Xray JSON: remarks как имя ключа, теги outbound'ов — как имена серверов внутри."""
    out = copy.deepcopy(cfg)
    remarks = str(out.get("remarks") or "")
    if _platform_name_rejected(remarks, platform):
        return None
    if remarks and _platform_tags_in(remarks):
        cleaned = _strip_platform_tags(remarks)
        if cleaned:
            out["remarks"] = cleaned

    drop: set[str] = set()
    rename: dict[str, str] = {}
    used: set[str] = set()
    new_outbounds: list = []
    had_proxy = False
    kept_proxy = False
    for ob in out.get("outbounds") or []:
        if not isinstance(ob, dict):
            new_outbounds.append(ob)
            continue
        proto = str(ob.get("protocol") or "").lower()
        is_proxy = bool(proto) and proto not in _XRAY_SYSTEM_PROTOCOLS
        if is_proxy:
            had_proxy = True
        tag = str(ob.get("tag") or "")
        if tag and _platform_name_rejected(tag, platform):
            drop.add(tag)
            continue
        if tag and _platform_tags_in(tag):
            new_tag = _unique_stripped_tag(tag, used)
            if new_tag != tag:
                rename[tag] = new_tag
            ob["tag"] = new_tag
        elif tag:
            used.add(tag)
        if is_proxy:
            kept_proxy = True
        new_outbounds.append(ob)
    if had_proxy and not kept_proxy:
        return None
    if "outbounds" in out:
        out["outbounds"] = new_outbounds

    routing = out.get("routing")
    if isinstance(routing, dict):
        rules = []
        for rule in routing.get("rules") or []:
            if not isinstance(rule, dict):
                rules.append(rule)
                continue
            if "outboundTag" in rule:
                mapped = _map_xray_tag(rule.get("outboundTag"), drop, rename)
                if mapped is None:
                    continue
                rule["outboundTag"] = mapped
            rules.append(rule)
        routing["rules"] = rules
        if "balancers" in routing:
            balancers = []
            for bal in routing.get("balancers") or []:
                if not isinstance(bal, dict):
                    balancers.append(bal)
                    continue
                if isinstance(bal.get("selector"), list):
                    bal["selector"] = [
                        mapped for t in bal["selector"]
                        if (mapped := _map_xray_tag(t, drop, rename))
                    ]
                if "fallbackTag" in bal:
                    mapped = _map_xray_tag(bal.get("fallbackTag"), drop, rename)
                    if mapped is None:
                        bal.pop("fallbackTag", None)
                    else:
                        bal["fallbackTag"] = mapped
                if bal.get("selector") == []:
                    continue
                balancers.append(bal)
            routing["balancers"] = balancers

    observatory = out.get("burstObservatory")
    if isinstance(observatory, dict) and isinstance(observatory.get("subjectSelector"), list):
        observatory["subjectSelector"] = [
            mapped for t in observatory["subjectSelector"]
            if (mapped := _map_xray_tag(t, drop, rename))
        ]
    return out


def filter_xray_configs_by_platform(configs: Any, platform: Optional[str]) -> Any:
    """Тот же отбор, что у текстовых ключей: чужая метка выкидывается, своя стирается из имени."""
    was_list = isinstance(configs, list)
    if isinstance(configs, dict):
        items = [configs]
    elif isinstance(configs, list):
        items = [c for c in configs if isinstance(c, dict)]
    else:
        return configs
    out = []
    for cfg in items:
        filtered = _filter_one_xray_config(cfg, platform)
        if filtered is not None:
            out.append(filtered)
    if not was_list:
        return out[0] if len(out) == 1 else None
    return out


# Разрешённые темы для пути /sub/{uuid}/{theme}
SUBSCRIPTION_PATH_THEMES = frozenset(('android', 'apple', 'router'))


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def root_maintenance(request: Request):
    """Корень домена — нейтральная заглушка (без /sub/ ничего не отдаём).

    Версия в заголовке X-Subpage-Version — чтобы снаружи проверить релиз
    без тела страницы (curl -I /).
    """
    headers = {"X-Subpage-Version": SUBPAGE_VERSION}
    if request.method == "HEAD":
        return Response(status_code=503, headers=headers)
    return templates.TemplateResponse(
        request=request,
        name="maintenance.html",
        status_code=503,
        headers=headers,
    )


@app.get("/sub/{uuid}/info", response_class=Response)
async def get_subscription_info(uuid: str, request: Request):
    """Страница сводки о подписке без ключей подключения."""
    if not is_valid_uuid(uuid):
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))

    user_agent = request.headers.get('user-agent', '')
    if not is_browser(user_agent):
        return RedirectResponse(url=f"/sub/{uuid}", status_code=302)

    try:
        client = getattr(request.app.state, 'http_client', None)
        if not client:
            client = httpx.AsyncClient(timeout=10.0, **_api_proxy_kwargs())
            close_client = True
        else:
            close_client = False
        try:
            resp = await client.get(f"{API_BASE_URL}/api/sub/{uuid}/info")
        finally:
            if close_client:
                await client.aclose()
    except Exception as e:
        logger.error(f"Info API error for {uuid}: {e}")
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))

    if resp.status_code == 404:
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))
    if resp.status_code != 200:
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))

    try:
        info_data = resp.json()
    except Exception:
        info_data = {}

    if not info_data.get('isFound'):
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))

    if info_data.get('userStatus') == 'BLOCKED':
        return templates.TemplateResponse(request=request, name="blocked.html", context={
            "project_name": info_data.get('meta', {}).get('projectName') or PROJECT_NAME,
            "support_url": info_data.get('meta', {}).get('supportUrl') or SUPPORT_URL,
            "support_link": info_data.get('meta', {}).get('supportUrl') or SUPPORT_URL,
            "website_url": resolve_subpage_url(WEBSITE_URL, info_data.get('user') or {}, uuid),
        })

    meta = info_data.get('meta') or {}
    scheme, host = _get_forwarded_scheme_host(request)
    ctx = {
        "project_name": meta.get('projectName') or PROJECT_NAME,
        "support_url": meta.get('supportUrl') or SUPPORT_URL or "#",
        "info": info_data,
        "connect_url": meta.get('connectUrl') or f"{scheme}://{host}/sub/{uuid}",
    }
    return templates.TemplateResponse(
        request=request,
        name=resolve_theme_template("info.html"),
        context=ctx,
    )


@app.get("/sub/{uuid}/{theme}", response_class=Response)
async def get_subscription_themed(uuid: str, theme: str, request: Request):
    """Страница подписки по явному пути: /sub/uuid/android, /sub/uuid/router, и т.д."""
    theme_lower = theme.lower()
    if theme_lower not in SUBSCRIPTION_PATH_THEMES:
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))
    request.state._subscription_theme_override = theme_lower
    return await get_subscription(uuid, request)


@app.get("/sub/{uuid}", response_class=Response)
async def get_subscription(uuid: str, request: Request):
    """Основной endpoint для получения подписки"""
    # Валидация UUID для защиты от брутфорса
    if not is_valid_uuid(uuid):
        logger.warning(f"Невалидный UUID получен: {uuid}")
        return subscription_not_found_response(request, request.headers.get('user-agent', ''))
    
    user_agent = request.headers.get('user-agent', '')
    
    # Извлекаем данные устройства от клиента для передачи в бот
    client_hwid, client_os, client_os_ver, client_model, user_agent = _sanitize_client_device(
        request.headers.get('x-hwid', '') or request.headers.get('X-HWID', ''),
        request.headers.get('x-device-os', '') or request.headers.get('X-Device-OS', ''),
        request.headers.get('x-ver-os', '') or request.headers.get('X-Ver-OS', ''),
        request.headers.get('x-device-model', '') or request.headers.get('X-Device-Model', ''),
        user_agent,
    )
    client_ip = request.client.host if request.client else ''
    
    # Определяем тип клиента для логирования (браузер проверяем первым, иначе
    # UA Яндекса/Алисы с подстрокой 'happ' ошибочно подписывался как Happ)
    is_browser_client = is_browser(user_agent)
    is_happ_client = (not is_browser_client) and ('happ/' in user_agent.lower() if user_agent else False)
    client_type = "Happ" if is_happ_client else ("Браузер" if is_browser_client else "Приложение")
    
    logger.info(f"📱 Запрос от {client_type} для {uuid}")
    logger.debug(f"   User-Agent: {user_agent[:120]}")
    if client_hwid:
        logger.debug(f"   Устройство: HWID={client_hwid[:20]}..., OS={client_os}, Ver={client_os_ver}, Model={client_model}")

    force_api_for_hwid_block = False
    if client_hwid and not is_browser(user_agent):
        try:
            from devices.database import is_hwid_blocked
            if await is_hwid_blocked(client_hwid.strip()):
                force_api_for_hwid_block = True
                logger.info(
                    f"🚫 [{client_type}] HWID в blocklist для {uuid} — запрос к API (минуя кэш)"
                )
                logger.debug(f"   HWID={client_hwid[:20]}...")
        except Exception as e:
            logger.debug(f"HWID blocklist check in subpage: {e}")
        # Корзина устройств (xuiweb): удалённое клиентом устройство — мимо кэша, за заглушкой.
        # Проверяем только при включённом кэше подписок — без кэша xuiweb и так всё решает сам.
        if USE_REDIS and client_hwid and not is_browser(user_agent) and not force_api_for_hwid_block:
            try:
                _tc = getattr(request.app.state, 'http_client', None)
                from urllib.parse import quote as _q_trash
                _turl = f"{API_BASE_URL}/devices/{uuid}/trash/{_q_trash(client_hwid.strip(), safe='')}"
                if _tc:
                    _tr = await _tc.get(_turl, timeout=2)
                else:
                    async with httpx.AsyncClient(timeout=2) as _c:
                        _tr = await _c.get(_turl)
                if _tr.status_code == 200 and (_tr.json() or {}).get('trashed'):
                    force_api_for_hwid_block = True
                    logger.info(f"🗑 [{client_type}] Устройство в корзине для {uuid} — запрос к API (минуя кэш)")
            except Exception as e:
                logger.debug(f"Device trash check in subpage: {e}")

    # ── Проверка обязательности HWID ──────────────────────────────────────────
    # Браузеры не проверяем — они открывают веб-страницу подписки, HWID не шлют.
    if REQUIRE_HWID and not is_browser(user_agent) and not client_hwid:
        logger.info(f"🚫 [{client_type}] HWID не передан для {uuid} — отдаём заглушку (REQUIRE_HWID=true)")
        logger.debug(f"   User-Agent: {user_agent[:120]}")
        return Response(content=pick_unsupported_stub_b64('hwid'), media_type="text/plain", status_code=200)

    # ── Белый список приложений (ALLOWED_APP_USER_AGENTS) ─────────────────────
    # Если список задан, пропускаем только приложения из него.
    # Браузеры не затрагиваются — они идут по своей ветке HTML.
    if ALLOWED_APP_USER_AGENTS and not is_browser(user_agent):
        ua_lower = (user_agent or "").lower()
        if not any(pattern in ua_lower for pattern in ALLOWED_APP_USER_AGENTS):
            logger.info(
                f"🚫 [{client_type}] UA не в белом списке ALLOWED_APP_USER_AGENTS "
                f"для {uuid} — отдаём заглушку"
            )
            logger.debug(f"   User-Agent: {user_agent[:120]}")
            return Response(content=pick_unsupported_stub_b64('ua'), media_type="text/plain", status_code=200)
    
    # Сначала проверяем свежий кэш (Redis или SQLite, TTL < REDIS_CACHE_TTL)
    # ВАЖНО: Если Redis доступен и TTL истек, get_cache вернет None, чтобы сделать запрос к API
    # SQLite fallback используется только если Redis недоступен
    sub_data = await get_cache(uuid, use_stale=False)
    cache_source = "новый кэш (Redis/SQLite)" if sub_data else None
    
    # Проверяем дебаунсинг - если запрос на тот же UUID пришел недавно, используем кэш
    should_fetch_from_api = True
    
    if sub_data:
        # Свежий кэш есть - используем его, не делаем запрос к API
        if force_api_for_hwid_block:
            sub_data = None
            should_fetch_from_api = True
        elif is_xray_json_client_ua(user_agent) and not sub_data.get('xrayConfig'):
            logger.info(
                f'🔄 [{client_type}] Кэш для {uuid} без xrayConfig — повторный запрос к API '
                f'(кэш мог быть записан из браузера)'
            )
            sub_data = None
            should_fetch_from_api = True
        else:
            links_count = len(sub_data.get('links', []))
            is_found = sub_data.get('isFound', False)
            cache_timestamp = sub_data.get('_cache_timestamp', 'N/A')
            cache_age = "свежий" if sub_data.get('_cache_fresh', False) else "устаревший"
            logger.info(f"✅ [{client_type}] Используем {cache_age} кэш для {uuid} из {cache_source} (isFound: {is_found}, links: {links_count}, timestamp: {cache_timestamp})")
            should_fetch_from_api = False
    elif await check_debounce(uuid):
        # Дебаунсинг активен - запрос был недавно (в течение 2 секунд)
        # ВАЖНО: Проверяем сначала свежий кэш (может быть обновлен после предыдущего запроса к API)
        logger.debug(f"⏱️ [{client_type}] Дебаунсинг активен для {uuid}, проверяем кэш (сначала свежий, потом устаревший)")
        
        # Сначала пробуем свежий кэш
        sub_data = await get_cache(uuid, use_stale=False)
        cache_source_debounce = "Redis (свежий)" if sub_data else None

        # Если свежего кэша нет, пробуем устаревший
        if not sub_data:
            logger.debug(f"Свежего кэша нет для {uuid}, пробуем устаревший")
            sub_data = await get_cache(uuid, use_stale=True)
            cache_source_debounce = "Redis (устаревший)" if sub_data else None
        
        if sub_data:
            if force_api_for_hwid_block:
                sub_data = None
                should_fetch_from_api = True
            elif is_xray_json_client_ua(user_agent) and not sub_data.get('xrayConfig'):
                logger.info(
                    f'🔄 [{client_type}] Дебаунс-кэш для {uuid} без xrayConfig — запрос к API'
                )
                sub_data = None
                should_fetch_from_api = True
            else:
                links_count = len(sub_data.get('links', []))
                is_found = sub_data.get('isFound', False)
                cache_timestamp = sub_data.get('_cache_timestamp', 'N/A')
                cache_age = "свежий" if sub_data.get('_cache_fresh', False) else "устаревший"
                logger.info(
                    f"⏱️ [{client_type}] Дебаунсинг активен для {uuid}, используем {cache_age} кэш "
                    f"из {cache_source_debounce} (isFound: {is_found}, links: {links_count}, "
                    f"timestamp: {cache_timestamp})"
                )
                should_fetch_from_api = False
        else:
            logger.warning(
                f"Дебаунсинг активен для {uuid}, но кэша нет — ответ 404"
            )
            return subscription_not_found_response(request, user_agent)
    
    # Если данных нет в кэше и дебаунсинг не активен, делаем запрос к API
    if should_fetch_from_api and not sub_data:
        if USE_REDIS:
            logger.info(f"🔄 [{client_type}] Кэш не найден для {uuid}, делаем запрос к API")
        else:
            logger.debug(f"🔄 [{client_type}] Запрос к API для {uuid} (USE_REDIS=false, кэш подписок выкл.)")
        try:
            client = getattr(request.app.state, 'http_client', None)
            if not client:
                client = httpx.AsyncClient(timeout=API_TIMEOUT, follow_redirects=False, **_api_proxy_kwargs())
                use_fallback_client = True
            else:
                use_fallback_client = False
            try:
                # Важно: используем /api/sub/{uuid}, а не /sub/{uuid}
                api_url = f"{API_BASE_URL}/api/sub/{uuid}"
                # Добавляем заголовки, чтобы API вернул JSON, а не текстовую подписку
                # Ключевые заголовки: Sec-Fetch-Dest: document и Sec-Fetch-Mode: navigate
                # Это заставляет Caddy вернуть JSON вместо Base64 подписки
                headers = {
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
                'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
                'Accept-Encoding': 'gzip, deflate, br',
                'User-Agent': (
                    user_agent if user_agent and not is_browser(user_agent) else
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/192.0.2.1 Safari/537.36'
                ),
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document',  # Ключевой заголовок!
                'Sec-Fetch-Mode': 'navigate',   # Ключевой заголовок!
                'Sec-Fetch-Site': 'none',
                'Sec-Fetch-User': '?1',
                'Cache-Control': 'max-age=0'
                }
                
                # Передаем данные устройства от клиента в бот для логирования
                # Эти заголовки будут использованы ботом для записи в devices.db
                if client_hwid:
                    headers['X-Forwarded-HWID'] = client_hwid
                if client_os:
                    headers['X-Forwarded-Device-OS'] = client_os
                if client_os_ver:
                    headers['X-Forwarded-Ver-OS'] = client_os_ver
                if client_model:
                    headers['X-Forwarded-Device-Model'] = client_model
                if user_agent:
                    headers['X-Forwarded-User-Agent'] = user_agent  # Оригинальный User-Agent от клиента
                if client_ip:
                    headers['X-Forwarded-For'] = client_ip  # IP адрес клиента
                # Логируем детали запроса к API
                logger.info(f"📤 API GET /api/sub/{uuid}")
                logger.debug(f"   URL: {api_url}")
                logger.debug(
                    f"   Заголовки: Accept={headers.get('Accept', 'N/A')[:50]}, "
                    f"User-Agent={headers.get('User-Agent', 'N/A')[:50]}, "
                    f"Sec-Fetch-Dest={headers.get('Sec-Fetch-Dest', 'N/A')}"
                )
                response = await client.get(api_url, headers=headers, timeout=API_TIMEOUT)
                
                # Проверяем редиректы
                if response.status_code in (301, 302, 303, 307, 308):
                    redirect_url = response.headers.get('Location', '')
                    logger.warning(f"Получен редирект {response.status_code}")
                    logger.debug(f"   Location: {redirect_url}")
                    # Если редирект на /sub/ вместо /api/sub/, это проблема
                    if '/sub/' in redirect_url and '/api/sub/' not in redirect_url:
                        logger.error(f"Редирект уводит с /api/sub/ на /sub/. Это причина проблемы!")
                        raise ValueError(f"API редиректит на /sub/ вместо /api/sub/. Проверьте конфигурацию прокси.")
                    # Следуем редиректу вручную
                    if redirect_url.startswith('http'):
                        api_url = redirect_url
                    else:
                        api_url = f"{API_BASE_URL}{redirect_url}"
                    logger.info(f"Следуем редиректу ({response.status_code})")
                    logger.debug(f"   URL: {api_url}")
                    response = await client.get(api_url, headers=headers, timeout=API_TIMEOUT)
                
                response.raise_for_status()
                
                content_type = response.headers.get('content-type', '').lower()
                content_encoding = response.headers.get('content-encoding', '').lower()
                is_json_content_type = 'application/json' in content_type
                response_text = response.text.strip()
                
                if not response_text:
                    logger.warning(f"Пустой ответ от API для {uuid}")
                    raise ValueError("API вернул пустой ответ")
                
                looks_like_json = response_text.startswith('{') or response_text.startswith('[')
                logger.info(
                    f"📥 API {uuid}: HTTP {response.status_code}, "
                    f"size={len(response.content)}b, json={looks_like_json}"
                )
                logger.debug(f"   Content-Type: {content_type}")
                logger.debug(f"   Content-Encoding: {content_encoding or 'нет'}")
                logger.debug(f"   Preview: {response_text[:200]}")
                
                if not is_json_content_type and not looks_like_json:
                    logger.error(
                        f"API вернул не-JSON для {uuid}: Content-Type={content_type}, "
                        f"size={len(response_text)}b"
                    )
                    logger.debug(f"   Body preview: {response_text[:500]}")
                    raise ValueError(f"API вернул не JSON ответ. URL: {api_url}, Content-Type: {content_type}")
                
                try:
                    if looks_like_json:
                        sub_data = json.loads(response_text)
                    else:
                        sub_data = response.json()
                    
                    links_count = len(sub_data.get('links', []))
                    is_found = sub_data.get('isFound', False)
                    user_data = sub_data.get('user') or {}
                    days_left = user_data.get('daysLeft', 'N/A')
                    is_active = user_data.get('isActive', False)
                    logger.info(
                        f"📊 API {uuid}: isFound={is_found}, isActive={is_active}, "
                        f"daysLeft={days_left}, links={links_count}, json={len(response_text)}b"
                    )
                    if links_count > 0:
                        for i, link in enumerate(sub_data.get('links', [])[:3], 1):
                            logger.debug(f"   link[{i}]: {link[:200]}")
                        if links_count > 3:
                            logger.debug(f"   ... ещё {links_count - 3} ссылок")
                    logger.debug(f"   JSON preview: {response_text[:500]}")
                    
                except (ValueError, json.JSONDecodeError) as e:
                    logger.error(f"Ошибка парсинга JSON от API для {uuid}: {e}")
                    logger.debug(f"   URL: {api_url}, Content-Type: {content_type}, size={len(response_text)}b")
                    logger.debug(f"   Body preview: {response_text[:500]}")
                    raise
                
                # Сохраняем данные в Redis-кэш (если USE_REDIS=true)
                # Ответы «на устройство» (заглушки по HWID) не кэшируем по uuid —
                # иначе их получат остальные устройства этой подписки.
                _per_device_stub = ((sub_data or {}).get('user') or {}).get('userStatus') in (
                    'HWID_BLOCKED', 'DEVICE_LIMIT', 'DEVICE_REMOVED',
                )
                if sub_data and USE_REDIS and _per_device_stub:
                    logger.debug(f"Заглушка по устройству для {uuid} — в кэш не пишем")
                elif sub_data and USE_REDIS:
                    sub_data['_cache_timestamp'] = time.time()
                    sub_data['_cache_fresh'] = True

                    links_count = len(sub_data.get('links', []))
                    is_found = sub_data.get('isFound', False)
                    days_left = (sub_data.get('user') or {}).get('daysLeft', 'N/A')
                    logger.debug(
                        f"Сохранение в Redis для {uuid}: isFound={is_found}, "
                        f"links={links_count}, daysLeft={days_left}"
                    )

                    try:
                        if await save_cache(uuid, sub_data):
                            logger.info(
                                f"✅ Данные подписки {uuid} сохранены в Redis "
                                f"(isFound: {is_found}, links: {links_count})"
                            )
                        else:
                            logger.warning(f"⚠️ Не удалось сохранить {uuid} в Redis-кэш")
                    except Exception as e:
                        logger.error(f"❌ Ошибка сохранения в Redis для {uuid}: {e}", exc_info=True)
                elif sub_data:
                    logger.debug(f"Кэш подписок выключен (USE_REDIS=false), {uuid} не сохраняем")
                    
            finally:
                if use_fallback_client and client:
                    await client.aclose()
                
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as e:
            logger.warning(f"Не удалось подключиться к API для {uuid}: {e}. Пробуем Redis-кеш.")
            if not sub_data:
                sub_data = await get_cache(uuid, use_stale=False)
            if not sub_data:
                sub_data = await get_cache(uuid, use_stale=True)
                if sub_data:
                    logger.info(f"✅ [{client_type}] Используем устаревший Redis-кеш для {uuid} (API недоступно, таймаут)")
                    
        except httpx.HTTPStatusError as e:
            # HTTP ошибка (404, 500 и т.д.)
            if e.response.status_code == 404:
                if USE_REDIS:
                    logger.info(f"404 для {uuid}, кэшируем на 1 минуту")
                    fake_404_data = {'isFound': False, 'user': {}, 'links': []}
                    try:
                        await save_cache(uuid, fake_404_data)
                    except Exception:
                        pass
                else:
                    logger.debug(f"404 для {uuid} (USE_REDIS=false, в кэш не пишем)")
                
                # Пробуем использовать кэш если есть (404 не требует устаревшего кэша)
                if not sub_data:
                    sub_data = await get_cache(uuid, use_stale=False)
            elif e.response.status_code in (502, 503, 504):
                logger.warning(
                    f"Backend недоступен ({e.response.status_code}) для {uuid}. Пробуем кэш."
                )
                if not sub_data:
                    sub_data = await get_cache(uuid, use_stale=False)
                if not sub_data:
                    sub_data = await get_cache(uuid, use_stale=True)
                    if sub_data:
                        logger.info(
                            f"✅ [{client_type}] Используем устаревший Redis-кеш для {uuid} "
                            f"(backend {e.response.status_code})"
                        )
            else:
                logger.warning(f"HTTP ошибка {e.response.status_code} для {uuid}. Пробуем Redis-кеш.")
                if not sub_data:
                    sub_data = await get_cache(uuid, use_stale=True)
                    if sub_data:
                        logger.info(f"✅ [{client_type}] Используем устаревший Redis-кеш для {uuid} (HTTP ошибка {e.response.status_code})")
                    
        except Exception as e:
            logger.error(f"Неожиданная ошибка при запросе API для {uuid}: {e}", exc_info=True)
            if not sub_data:
                sub_data = await get_cache(uuid, use_stale=True)
                if sub_data:
                    logger.info(f"✅ [{client_type}] Используем устаревший Redis-кеш для {uuid} (неожиданная ошибка API)")
        
        # Если данных все еще нет - возвращаем ошибку
            # ВАЖНО: для приложений (Happ, INCY) при таймауте лучше вернуть пустую подписку
        # чтобы приложение не показывало ошибку пользователю, а просто не обновляло подписку
        if not sub_data:
            logger.warning(f"API недоступно и кэша нет для {uuid} — ответ 404")
            return subscription_not_found_response(request, user_agent)
    
    # UUID не найден в БД — 404 без подписки (браузер и VPN-клиенты)
    if not sub_data or not sub_data.get('isFound'):
        logger.info(f"Подписка не найдена для {uuid}")
        return subscription_not_found_response(request, user_agent)
    
    if PLATFORM_FILTER_ENABLED and sub_data:
        # Не правим объект из кэша: следующий запрос может быть с другой ОС.
        sub_data = dict(sub_data)
        _plat = classify_platform_from_x_device_os(client_os)
        sub_data['links'] = filter_subscription_links_by_platform(sub_data.get('links', []), _plat)
        if sub_data.get('xrayConfig') is not None:
            _before = sub_data.get('xrayConfig')
            _before_n = len(_before) if isinstance(_before, list) else (1 if isinstance(_before, dict) else 0)
            sub_data['xrayConfig'] = filter_xray_configs_by_platform(_before, _plat)
            _after = sub_data.get('xrayConfig')
            _after_n = len(_after) if isinstance(_after, list) else (1 if isinstance(_after, dict) else 0)
            if _after_n != _before_n:
                logger.info(
                    f"[PLATFORM_FILTER] json {uuid}: {_before_n} → {_after_n} "
                    f"(os={client_os or '—'}, platform={_plat or 'all'})"
                )

    try:
        # Если отдали из кэша — логируем устройство в xuiweb (fire-and-forget)
        if not should_fetch_from_api and sub_data and (client_hwid or (user_agent and not is_browser(user_agent))):
            response_size = len(json.dumps(sub_data, ensure_ascii=False).encode('utf-8'))
            asyncio.create_task(_log_device_to_api(
                uuid, client_hwid,
                client_os, client_os_ver, client_model, user_agent, client_ip, response_size,
            ))
        
        # Проверяем статус блокировки (BLOCKED и DISABLED считаем заблокированным)
        user_status = (sub_data.get('user') or {}).get('userStatus')
        if user_status in ('BLOCKED', 'DISABLED'):
            if is_browser(user_agent):
                # Для браузера показываем страницу блокировки
                return templates.TemplateResponse(request=request, name="blocked.html", context={
                    "project_name": PROJECT_NAME,
                    "support_url": SUPPORT_URL,
                    "support_link": SUPPORT_URL,
                    "website_url": resolve_subpage_url(WEBSITE_URL, (sub_data.get('user') or {}), uuid)
                })
            else:
                # Для приложений возвращаем base64-vless-заглушку. Текст берём из
                # кастомного списка BLOCKED (общий с xuiweb), случайной фразой;
                # если список пуст — дефолт "Вы были заблокированы".
                blocked_base64 = pick_unsupported_stub_b64('blocked')
                profile_title_b64 = base64.b64encode(PROJECT_NAME.encode('utf-8')).decode('utf-8')
                headers = {'Profile-Title': f"base64:{profile_title_b64}"}
                return Response(content=blocked_base64, media_type='text/plain', headers=headers)

        # Истечение срока и лимит устройств: полный ответ (links / userStatus) собирает xuiweb.
        # Здесь только не даём отдать Xray JSON клиенту — иначе при «режиме JSON-подписки»
        # упрёмся в ветку ниже и покажем старый конфиг из кэша вместо заглушек в links.

        _stub_user_statuses = frozenset(
            ('EXPIRED', 'DEVICE_LIMIT', 'BLOCKED', 'DISABLED', 'HWID_BLOCKED', 'DEVICE_REMOVED')
        )

        if is_browser(user_agent):
            # Для браузера рендерим HTML страницу
            links = sub_data.get('links', [])
            user = sub_data.get('user') or {}
            if not links and (user.get('userStatus') not in _stub_user_statuses):
                logger.warning(f"⚠️ Нет ссылок для {uuid} в браузере — 404")
                return subscription_not_found_response(request, user_agent)
            subscription_url = sub_data.get('REDACTED_CONFIG_VALUEUrl', '')
            
            # Формируем универсальную ссылку (текущий URL) с учётом X-Forwarded-Proto (https за прокси)
            current_url = _get_request_url(request)
            
            # Формируем ссылки для авто-настройки (с правильной схемой https за reverse proxy)
            scheme, host = _get_forwarded_scheme_host(request)
            base_redirect_url = f"{scheme}://{host}/redirect_app"
            auto_add_link = f"{base_redirect_url}?target={quote_plus('happ://add/' + current_url)}"
            incy_auto_add_link = f"{base_redirect_url}?target={quote_plus('incy://add/' + current_url)}"
            
            # Получаем тему: из пути (/sub/uuid/android) или из переменной окружения
            subscription_theme = getattr(request.state, '_REDACTED_CONFIG_VALUE_theme_override', None) or os.getenv("SUBSCRIPTION_THEME", "").lower()
            if subscription_theme == 'happcrypt':
                subscription_theme = 'REDACTED_CONFIG_VALUE'
            
            # QR страницы (Happ и остальные темы) и два кода страницы BRN Node.
            qr_code_data = _qr_png_data_uri(current_url)
            subscription_link = f"{scheme}://{host}/sub/{uuid}"
            qr_sub_data = _qr_png_data_uri(subscription_link)
            qr_apk_data = _qr_png_data_uri(BRN_NODE_APK_URL)
            
            # Формируем sub_details для совместимости с шаблоном
            expires_at = user.get('expiresAt', '')
            days_left = user.get('daysLeft', 0)
            
            # Вычисляем total_days (общий срок подписки)
            created_at = user.get('createdAt', '')
            total_days = 30  # Значение по умолчанию
            
            # Форматируем время окончания
            end_date_msk_str = '—'
            time_left_str = '—'
            if expires_at:
                try:
                    dt = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
                    # Конвертируем в московское время (MSK)
                    msk_tz = ZoneInfo("Europe/Moscow")
                    dt_msk = dt.astimezone(msk_tz)
                    end_date_msk_str = dt_msk.strftime('%d.%m.%Y')
                    # Вычисляем оставшееся время (используем UTC для точности)
                    now_utc = datetime.now(timezone.utc)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    delta = dt - now_utc
                    if delta.total_seconds() > 0:
                        if days_left > 0:
                            time_left_str = f"{days_left} дн."
                        else:
                            hours = int(delta.total_seconds() // 3600)
                            time_left_str = f"{hours} ч."
                    
                    # Вычисляем total_days если есть дата создания
                    if created_at:
                        try:
                            created_dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                            total_delta = dt - created_dt
                            total_days = max(1, int(total_delta.days))
                        except Exception:
                            pass
                except Exception:
                    pass
            
            # Формируем limit_ip_display из данных API; если полей нет — игнорируем
            limit_ip = user.get('limitIp') or user.get('limit_ip')
            limit_ip_display_raw = user.get('limitIpDisplay') or user.get('limit_ip_display')
            has_limit_ip_info = 'limitIp' in user or 'limit_ip' in user or 'limitIpDisplay' in user or 'limit_ip_display' in user
            if has_limit_ip_info:
                if limit_ip and limit_ip > 0:
                    limit_ip_display = str(limit_ip)
                else:
                    limit_ip_display = limit_ip_display_raw or 'Без лимита'
            else:
                limit_ip_display = None  # API не вернул — не показываем блок
            
            sub_details = {
                'username': user.get('username', '—'),
                'time_left_str': time_left_str,
                'end_date_msk_str': end_date_msk_str,
                'limit_ip_display': limit_ip_display,
                'has_limit_ip_info': has_limit_ip_info,
                'days_left': days_left,
                'total_days': total_days,
                'sub_status': 'Активна' if user.get('isActive', False) else 'Истекла',
            }
            
            # Получаем первую ссылку как raw_vless_link
            raw_vless_link = links[0] if links else None
            
            # Формируем список серверов из ключей
            servers_list = []
            for idx, link in enumerate(links, 1):
                # Извлекаем название сервера из fragment (после #)
                server_name = f"Сервер {idx}"
                if '#' in link:
                    server_name = link.split('#')[1]
                    # Декодируем URL-encoded символы
                    server_name = unquote(server_name)
                else:
                    # Если нет названия, пытаемся извлечь из домена
                    try:
                        parsed = urlparse(link)
                        if parsed.hostname:
                            server_name = parsed.hostname.split('.')[0].capitalize()
                    except Exception:
                        pass
                
                servers_list.append({
                    'name': server_name,
                    'key': link
                })
            
            # Получаем данные о трафике для прогресс-бара
            traffic_used_bytes = 0
            traffic_limit_bytes = 0
            try:
                traffic_used_bytes = int(user.get('trafficUsedBytes', 0) or 0)
                traffic_limit_bytes = int(user.get('trafficLimitBytes', 0) or 0)
            except (ValueError, TypeError):
                traffic_used_bytes = 0
                traffic_limit_bytes = 0
            
            # Формируем контекст для шаблона
            context = {
                "request": request,
                "project_name": PROJECT_NAME,
                "support_url": SUPPORT_URL or "#",
                "support_link": SUPPORT_URL or "#",
                "website_url": resolve_subpage_url(WEBSITE_URL, user, uuid),
                "user": user,
                "links": links,
                "link": current_url,  # Универсальная ссылка
                "REDACTED_CONFIG_VALUE_url": subscription_url,
                "is_active": user.get('isActive', False),
                "days_left": days_left,
                "traffic_used": user.get('trafficUsed', '0'),
                "traffic_limit": user.get('trafficLimit', 'Unlimited'),
                "traffic_used_bytes": traffic_used_bytes,
                "traffic_limit_bytes": traffic_limit_bytes,
                "expires_at": expires_at,
                "username": user.get('username', ''),
                "sub_details": sub_details,
                "raw_vless_link": raw_vless_link,
                "qr_code_data": qr_code_data,
                "REDACTED_CONFIG_VALUE_link": subscription_link,
                "qr_sub_data": qr_sub_data,
                "brn_apk_url": BRN_NODE_APK_URL,
                "brn_windows_url": BRN_NODE_WINDOWS_URL,
                "qr_apk_data": qr_apk_data,
                "auto_add_link": auto_add_link,
                "incy_auto_add_link": incy_auto_add_link,
                # Ссылки на приложения
                "link_ios": LINK_IOS or "#",
                "link_ios_global": LINK_IOS_GLOBAL or "#",
                "link_android": LINK_ANDROID or "#",
                "link_android_apk": LINK_ANDROID_APK or "#",
                "link_incy_ios": LINK_INCY_IOS or "#",
                "link_incy_android": LINK_INCY_ANDROID or "#",
                "link_incy_android_apk": LINK_INCY_ANDROID_APK or "#",
                "link_incy_windows": LINK_INCY_WINDOWS or "#",
                "link_incy_mac": LINK_INCY_MAC or "#",
                "link_incy_linux": LINK_INCY_LINUX or "#",
                "link_windows": LINK_WINDOWS or "#",
                "link_mac": LINK_MAC or "#",
                "link_linux": LINK_LINUX or "#",
                "show_happ_app": _happ_has_store_links(),
                "show_incy_app": _incy_has_store_links(),
                # Список серверов с ключами
                "servers_list": servers_list,
                # Настройки интерфейса
                "enable_copy_keys": ENABLE_COPY_KEYS,
            }
            
            # Формируем Base64 ссылки подписки для отправки sendtv happ
            # Используем current_url (текущий URL страницы), как в основном проекте
            try:
                context['REDACTED_CONFIG_VALUE_base64'] = base64.b64encode(current_url.encode('utf-8')).decode('utf-8')
            except Exception:
                context['REDACTED_CONFIG_VALUE_base64'] = ''
            
            # Выбираем шаблон: путь /sub/uuid/android|apple|router или SUBSCRIPTION_THEME.
            # Кастомная тема главной страницы включает кастомные экраны платформ.
            installed_theme = os.getenv("SUBSCRIPTION_THEME", "").lower()
            if installed_theme == 'happcrypt':
                installed_theme = 'REDACTED_CONFIG_VALUE'
            use_custom = installed_theme == 'REDACTED_CONFIG_VALUE_custom'
            theme_map = {
                'REDACTED_CONFIG_VALUE': 'REDACTED_CONFIG_VALUE.html',
                'REDACTED_CONFIG_VALUE_custom': resolve_theme_template('REDACTED_CONFIG_VALUE.html', custom=True),
                'android': resolve_theme_template('android.html', custom=use_custom),
                'apple': resolve_theme_template('apple.html', custom=use_custom),
                'router': resolve_theme_template('router.html', custom=use_custom),
            }
            template_name = theme_map.get(subscription_theme, 'REDACTED_CONFIG_VALUE.html')
            
            ctx = {k: v for k, v in context.items() if k != 'request'}
            return templates.TemplateResponse(request=request, name=template_name, context=ctx)
        else:
            # Для приложений возвращаем текстовую подписку
            links = sub_data.get('links', [])
            user = sub_data.get('user') or {}  # API может вернуть user: null

            # ── Ветка Xray JSON формата ────────────────────────────────────────
            # Готовый JSON конфиг формируется в xuiweb с подстановкой UUID/Email.
            # При EXPIRED / DEVICE_LIMIT в ответе должны быть только заглушки в links,
            # без рабочего JSON — иначе клиент с JSON-подпиской не покажет текст заглушки.
            xray_config = sub_data.get('xrayConfig')
            user_status_app = (user or {}).get('userStatus')
            if user_status_app in ('EXPIRED', 'DEVICE_LIMIT', 'BLOCKED', 'DISABLED', 'HWID_BLOCKED', 'DEVICE_REMOVED'):
                xray_config = None

            # Логируем данные из кэша/API перед формированием ответа
            logger.debug(
                f"📋 Формирование ответа для {uuid} "
                f"({'кэш' if cache_source else 'API'}): links={len(links)}, "
                f"isFound={sub_data.get('isFound', False)}"
            )
            
            if not links:
                if user_status_app in _stub_user_statuses:
                    logger.warning(f"⚠️ Нет ссылок для {uuid} ({user_status_app}), отдаём заглушку")
                    fallback_link = "REDACTED_SUBSCRIPTION_URI"
                    links = [fallback_link]
                else:
                    logger.warning(
                        f"⚠️ Нет ссылок для активной подписки {uuid} — 404 "
                        f"(сохраняем серверы в приложении)"
                    )
                    return subscription_not_found_response(request, user_agent)
            
            # Определяем тип приложения по User-Agent
            ua_lower = user_agent.lower()
            is_happ = 'happ' in ua_lower
            is_incy = 'incy' in ua_lower
            is_v2raytun = 'v2raytun' in ua_lower
            
            # Формируем заголовок Subscription-Userinfo с временем окончания и трафиком
            user_info_header = None
            expires_at = user.get('expiresAt', '')
            
            # Получаем данные о трафике
            traffic_used_bytes = 0
            traffic_limit_bytes = 0
            try:
                traffic_used_bytes = int(user.get('trafficUsedBytes', 0) or 0)
                traffic_limit_bytes = int(user.get('trafficLimitBytes', 0) or 0)
            except (ValueError, TypeError):
                traffic_used_bytes = 0
                traffic_limit_bytes = 0
            
            if expires_at:
                try:
                    dt = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
                    # Если дата без timezone, считаем что это UTC
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    expire_timestamp = int(dt.timestamp())
                    
                    # Формат: upload=<bytes>; download=<bytes>; total=<bytes>; expire=<timestamp>
                    # Обычно весь трафик считается как download, upload = 0
                    # Или можно разделить пополам: upload = download = traffic_used_bytes / 2
                    # Используем подход: весь трафик = download, upload = 0
                    upload_bytes = 0
                    download_bytes = traffic_used_bytes
                    total_bytes = traffic_limit_bytes if traffic_limit_bytes > 0 else 0
                    
                    user_info_header = f"upload={upload_bytes}; download={download_bytes}; total={total_bytes}; expire={expire_timestamp}"
                except Exception as e:
                    logger.debug(f"Ошибка формирования Subscription-Userinfo: {e}")
            
            # Тело подписки — только сами ссылки (мета передаётся в HTTP-заголовках)
            all_lines = list(links)
            
            subscription_text = '\n'.join(all_lines)
            # Формируем Base64 payload как bytes (как в xuiweb) - это важно для Happ
            # ВАЖНО: base64.b64encode возвращает bytes, но для Response нужно передать bytes напрямую
            final_payload_bytes = base64.b64encode(subscription_text.encode('utf-8'))
            # Для Response используем bytes напрямую (как в xuiweb)
            final_payload = final_payload_bytes
            
            client_kind = 'Happ' if is_happ else 'INCY' if is_incy else 'V2RayTun' if is_v2raytun else 'app'
            logger.info(
                f"📤 Ответ {uuid} [{client_kind}]: links={len(links)}, "
                f"payload={len(final_payload)}b"
            )
            logger.debug(f"   User-Agent: {user_agent[:120]}")
            if len(all_lines) > 0:
                for i, line in enumerate(all_lines[:3], 1):
                    logger.debug(f"   line[{i}]: {line[:200]}")
                if len(all_lines) > 3:
                    logger.debug(f"   ... ещё {len(all_lines) - 3} строк")
            
            # Формируем HTTP заголовки ответа
            # Все параметры передаются через заголовки для всех клиентов (Happ, INCY и др.)
            # согласно официальной документации Happ — оба способа (заголовки и тело) поддерживаются

            def _safe_header(value: str) -> str:
                """HTTP-заголовки допускают только latin-1. URL-кодируем не-ASCII символы."""
                try:
                    value.encode('latin-1')
                    return value
                except (UnicodeEncodeError, UnicodeDecodeError):
                    from urllib.parse import quote
                    return quote(value, safe=':/?#[]@!$&\'()*+,;=%-._~')

            def _auto_header(value: str) -> str:
                """Для кастомных заголовков: ASCII без переносов — как есть;
                не-ASCII или многострочный текст — base64:<b64> (как announce)."""
                if '\n' in value or '\r' in value:
                    b64 = base64.b64encode(value.encode('utf-8')).decode('ascii')
                    return f"base64:{b64}"
                try:
                    value.encode('latin-1')
                    return value
                except (UnicodeEncodeError, UnicodeDecodeError):
                    b64 = base64.b64encode(value.encode('utf-8')).decode('ascii')
                    return f"base64:{b64}"

            app_key = detect_subscription_app(user_agent)
            profile = _merged_app_profile(app_key)
            headers = {
                'profile-update-interval': str(profile['update_interval_hours']),
                'update-always': 'true',
            }

            if profile.get('profile_title'):
                title_short = resolve_subpage_text(str(profile['profile_title']), user, uuid)[:25]
                profile_title_b64 = base64.b64encode(title_short.encode('utf-8')).decode('utf-8')
                headers['profile-title'] = f"base64:{profile_title_b64}"

            if user_info_header:
                headers['REDACTED_CONFIG_VALUE-userinfo'] = _safe_header(user_info_header)

            if profile.get('support_url'):
                _support_url = resolve_subpage_url(profile['support_url'], user, uuid)
                if _support_url:
                    headers['support-url'] = _safe_header(_support_url)

            if app_key in APP_SENDS_WEB_PAGE_URL and profile.get('profile_web_page_url'):
                _website_url = resolve_subpage_url(profile['profile_web_page_url'], user, uuid)
                if _website_url:
                    headers['profile-web-page-url'] = _safe_header(_website_url)

            if app_key in APP_SENDS_ANNOUNCE_URL and profile.get('announce_url'):
                _announce_url = resolve_subpage_url(profile['announce_url'], user, uuid)
                if _announce_url:
                    headers['announce-url'] = _safe_header(_announce_url)

            if profile.get('announce'):
                resolved_announce = resolve_subpage_text(profile['announce'], user, uuid)
                if resolved_announce:
                    announce_b64 = base64.b64encode(resolved_announce.encode('utf-8')).decode('utf-8')
                    headers['announce'] = f"base64:{announce_b64}"

            # Кастомные заголовки из админки / .env — через append (дубли имён разрешены).
            custom_header_pairs: list[tuple[str, str]] = []
            if EXTRA_SUBSCRIPTION_HEADERS:
                for _h_name, _h_value in EXTRA_SUBSCRIPTION_HEADERS:
                    custom_header_pairs.append((
                        _h_name,
                        _auto_header(resolve_subpage_text(_h_value, user, uuid)),
                    ))
                logger.info(
                    f"[RESP_HEADER] Применены кастомные заголовки: {len(custom_header_pairs)} шт."
                )
                logger.debug(
                    f"   Header names: {[n for n, _ in custom_header_pairs]}"
                )

            # ── Возврат Xray JSON (с теми же заголовками подписки) ───────────
            if xray_config:
                logger.info(f"📤 Ответ {uuid} [xray-json]: headers={len(headers)}")
                logger.debug(f"   Header keys: {list(headers.keys())}")
                resp = JSONResponse(content=xray_config, media_type='application/json', headers=headers)
                for _h_name, _h_val in custom_header_pairs:
                    resp.headers.append(_h_name, _h_val)
                return resp
            # ── Конец ветки Xray JSON ────────────────────────────────────────

            logger.debug(f"   Response headers: {list(headers.keys())}")
            resp = Response(content=final_payload, media_type='text/plain', headers=headers)
            for _h_name, _h_val in custom_header_pairs:
                resp.headers.append(_h_name, _h_val)
            return resp
            
    except Exception as e:
        logger.error(f"Error processing REDACTED_CONFIG_VALUE {uuid}: {e}", exc_info=True)
        return subscription_not_found_response(request, user_agent)

@app.get("/redirect_app", response_class=HTMLResponse)
async def redirect_app(request: Request, target: str = None):
    """Редирект на приложение (Happ, INCY, V2RayTun, BRN Node)."""
    if not target:
        return HTMLResponse("<h1>Ошибка: не указан URL.</h1>", status_code=400)

    app_name = "приложении"
    try:
        decoded = unquote(target).lower()
        if "happ://" in decoded:
            app_name = "Happ"
        elif "v2raytun://" in decoded:
            app_name = "V2RayTun"
        elif "incy://" in decoded:
            app_name = "INCY"
        elif "brn-node://" in decoded:
            app_name = "BRN Node"
    except Exception as e:
        logger.warning(f"Не удалось определить приложение из target: {e}")

    logger.info(f"Redirect app: app_name={app_name}")
    logger.debug(f"   target={target}")

    return templates.TemplateResponse(
        request=request,
        name="redirect_app.html",
        context={
            "target": target,
            "app_name": app_name,
            "support_link": SUPPORT_URL or "#",
        },
    )


async def _send_tv_to_happ(uid: str, base64_data: str) -> JSONResponse:
    """Проксирует отправку подписки на TV через check.happ.su."""
    if not uid or len(uid) != 5 or not uid.isalnum():
        return JSONResponse({"ok": False, "error": "invalid_uid"}, status_code=400)

    if not base64_data or not isinstance(base64_data, str):
        return JSONResponse({"ok": False, "error": "invalid_data"}, status_code=400)

    try:
        client_kwargs = {"timeout": 10.0}
        if HAPP_TV_PROXY:
            client_kwargs["proxy"] = HAPP_TV_PROXY
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                f"https://check.happ.su/sendtv/{uid}",
                json={"data": base64_data},
                headers={"Accept": "application/json"},
            )

        body_text = (resp.text or "")[:500]
        body_json = None
        try:
            body_json = resp.json()
        except Exception:
            pass

        logger.info(f"/sendtv/{uid} → check.happ.su status={resp.status_code}")
        logger.debug(
            f"   json={body_json if body_json is not None else 'N/A'} text={body_text!r}"
        )

        is_http_ok = 200 <= resp.status_code < 300
        is_body_ok = True
        if isinstance(body_json, dict):
            if body_json.get("ok") is False:
                is_body_ok = False
            elif str(body_json.get("status", "")).lower() in ("error", "fail", "failed"):
                is_body_ok = False
            elif body_json.get("error"):
                is_body_ok = False

        if is_http_ok and is_body_ok:
            return JSONResponse({"ok": True, "remote": body_json})

        return JSONResponse({
            "ok": False,
            "status": resp.status_code,
            "remote": body_json,
            "error": body_text or "remote_error",
        }, status_code=resp.status_code if not is_http_ok else 502)

    except httpx.TimeoutException:
        logger.error(f"/sendtv/{uid} failed: timeout")
        return JSONResponse({"ok": False, "error": "timeout"}, status_code=504)
    except Exception as e:
        logger.error(f"/sendtv/{uid} failed: {e}", exc_info=True)
        return JSONResponse({"ok": False, "error": "exception"}, status_code=500)


@app.get("/sendtv/{uid}")
async def send_tv_get(uid: str, data: str = ""):
    """Отправка подписки на TV (браузер → subpage через GET)."""
    return await _send_tv_to_happ(uid, data.strip())


@app.post("/sendtv/{uid}")
async def send_tv_post(uid: str, request: Request):
    """Отправка подписки на TV (legacy POST с JSON body)."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    base64_data = (payload or {}).get('data')
    return await _send_tv_to_happ(uid, base64_data)


if __name__ == '__main__':
    import uvicorn
    port = int(os.getenv("PORT", "3004"))
    host = os.getenv("HOST", "REDACTED_CONFIG_VALUE")
    logger.info(f"Subscription page 3XUIStore {host}:{port}")
    logger.info(f"API Base URL: {API_BASE_URL}")
    if API_PROXY:
        logger.info(f"API proxy: {_mask_proxy_url(API_PROXY)}")
    uvicorn.run("run:app", host=host, port=port)


