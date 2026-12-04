"""
website — Публичный сайт с личным кабинетом.
"""
# ─── Стандартная библиотека ──────────────────────────────────────────────────
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import time
from collections import defaultdict, OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

# ─── Пути (нужны до импорта сторонних/локальных модулей) ─────────────────────
script_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(script_dir)
# Cache-bust для CSS/JS/иконок кабинета (?v=). Поднимать при правке статики.
STATIC_ASSET_VERSION = '10.26'
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

# ─── Сторонние библиотеки ────────────────────────────────────────────────────
import aiosqlite
import httpx
import pytz
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

# ─── Загрузка .env (после sys.path, до локальных импортов) ───────────────────
# Сначала корень проекта, потом website/ (перекрывает корень)
load_dotenv(os.path.join(parent_dir, '.env'))
load_dotenv(os.path.join(script_dir, '.env'), override=True)

# ─── Локальные модули ────────────────────────────────────────────────────────
import db_helpers
from db_helpers import (
    get_web_user_by_email,
    create_web_user,
    save_web_auth_token,
    consume_web_auth_token,
    peek_web_auth_token,
    cleanup_web_auth_tokens,
    mint_or_refresh_subscription_portal_token,
    peek_subscription_portal_token,
    touch_subscription_portal_token,
    cleanup_subscription_portal_tokens,
    check_code_attempts,
    check_send_attempts,
    increment_code_attempt,
)
from email_sender import send_email, code_email_html, subscription_activated_html
from email_domain_policy import (
    SETTING_KEY as WEBSITE_CABINET_SETTING_KEY,
    config_from_setting_value,
    is_email_domain_allowed,
    EMAIL_DOMAIN_REJECT_MESSAGE,
)
from cabinet_apps import cabinet_apps_for_template, legacy_apps_from_settings, apps_for_cabinet
from website.maintenance import is_maintenance_enabled, is_maintenance_exempt_path, MAINTENANCE_MESSAGE
from src.pay import (
    create_yookassa_payment_shared,
    create_platega_payment_shared,
    create_paydex_payment_shared,
    create_yoomoney_quickpay,
    create_wata_payment_shared,
    create_wata_payment_traffic_renewal,
)
from src.device_upgrade_service import sort_renew_limit_pages, tariff_limit_not_below
from src.texts import TXT_DEVICES_MANAGE_REQUIRES_PAYMENT
from telegram_oidc import (
    build_authorize_url,
    exchange_code_for_tokens,
    generate_pkce_pair,
    profile_from_claims,
    telegram_id_from_claims,
    verify_id_token,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


# ─── БД ──────────────────────────────────────────────────────────────────────
DATABASE_NAME = os.path.join(parent_dir, 'vpn_bot.db')

async def db_get(query: str, params: tuple = ()) -> list:
    async with aiosqlite.connect(f'file:{DATABASE_NAME}?mode=ro', uri=True, timeout=10) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

async def db_one(query: str, params: tuple = ()):
    rows = await db_get(query, params)
    return rows[0] if rows else None

async def get_setting(key: str, default: str = '') -> str:
    row = await db_one("SELECT value FROM settings WHERE key = ?", (key,))
    return (row['value'] if row and row.get('value') else default) or default


async def get_website_cabinet_config() -> dict:
    raw = await get_setting(WEBSITE_CABINET_SETTING_KEY, '')
    return config_from_setting_value(raw)


async def email_registered_in_db(email: str) -> bool:
    row = await db_one(
        "SELECT 1 FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1",
        (email,),
    )
    return bool(row)


# Удаление emoji-символов из строки (например, для кнопки Platega, рядом с которой уже есть SVG-иконка).
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FA6F"
    "\U00002600-\U000027BF"
    "\U0001F1E0-\U0001F1FF"
    "\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)


def strip_emoji(text: str) -> str:
    if not text:
        return text
    cleaned = _EMOJI_RE.sub('', text)
    return re.sub(r'\s+', ' ', cleaned).strip()


# Прокси для check.happ.su (отправка подписки на TV). Пусто — напрямую.
HAPP_TV_PROXY = (os.getenv('HAPP_TV_PROXY') or '').strip() or None


# ─── SMTP (из .env) ───────────────────────────────────────────────────────────
def smtp_settings() -> dict:
    return {
        'host':     os.getenv('SMTP_HOST', ''),
        'port':     int(os.getenv('SMTP_PORT', '465')),
        'user':     os.getenv('SMTP_USER', ''),
        'password': os.getenv('SMTP_PASSWORD', ''),
        'from':     os.getenv('SMTP_FROM', ''),
    }

# ─── Платёжные реквизиты для сайта ───────────────────────────────────────────
# Если в .env заданы WEBSITE_YOOKASSA_* / WEBSITE_PLATEGA_* / WEBSITE_YOOMONEY_* — используем их.
# Иначе fallback на общие настройки из БД (те же что у бота).

async def _get_yookassa_creds() -> tuple:
    shop_id = os.getenv('WEBSITE_YOOKASSA_SHOP_ID', '').strip()
    secret  = os.getenv('WEBSITE_YOOKASSA_SECRET_KEY', '').strip()
    if shop_id and secret:
        return shop_id, secret
    return await get_setting('yookassa_shop_id'), await get_setting('yookassa_secret_key')

async def _get_platega_creds() -> tuple:
    merchant_id = os.getenv('WEBSITE_PLATEGA_MERCHANT_ID', '').strip()
    api_secret  = os.getenv('WEBSITE_PLATEGA_API_SECRET', '').strip()
    if merchant_id and api_secret:
        return merchant_id, api_secret
    return await get_setting('platega_merchant_id'), await get_setting('platega_api_secret')

async def _get_yoomoney_creds() -> tuple:
    """Тройка YooMoney как в админке: account, token, notification_secret.

    Для каждого поля: WEBSITE_YOOMONEY_* в .env переопределяет значение из БД
    (``yoomoney_account``, ``yoomoney_token``, ``yoomoney_notification_secret``).

    Обязательны: account (получатель в quickpay-URL) и notification_secret
    (проверка подписи входящих webhook'ов). token используется только как
    API-fallback (operation-history) — без него платежи и webhook'и работают.
    """
    env_acc = os.getenv('WEBSITE_YOOMONEY_ACCOUNT', '').strip()
    env_tok = os.getenv('WEBSITE_YOOMONEY_TOKEN', '').strip()
    env_sec = os.getenv('WEBSITE_YOOMONEY_NOTIFICATION_SECRET', '').strip()
    db_acc = (await get_setting('yoomoney_account')) or ''
    db_tok = (await get_setting('yoomoney_token')) or ''
    db_sec = (await get_setting('yoomoney_notification_secret')) or ''
    return (env_acc or db_acc, env_tok or db_tok, env_sec or db_sec)

async def _get_wata_creds(channel: str = 'wata') -> tuple:
    """Wata / Wata 2: access_token и terminal public id.

    Сначала WEBSITE_WATA*_ / WEBSITE_WATA2_*, затем общие ENV, затем БД.
    """
    from src.pay.wata import resolve_wata_channel
    meta = resolve_wata_channel(channel)
    env_tok = (
        os.getenv(f'WEBSITE_{meta["env_token"]}', '').strip()
        or os.getenv(meta['env_token'], '').strip()
    )
    env_pid = (
        os.getenv(f'WEBSITE_{meta["env_pid"]}', '').strip()
        or os.getenv(meta['env_pid'], '').strip()
    )
    tok = env_tok or (await get_setting(meta['token_key'])) or ''
    pid = env_pid or (await get_setting(meta['pid_key'])) or ''
    return tok, pid

# ─────────────────────────────────────────────────────────────────────────────

async def send_code_email(email: str, code: str) -> bool:
    s = smtp_settings()
    project_name = await get_setting('project_name', 'VPN')
    return await send_email(
        to=email,
        subject=f"Код входа: {code} — {project_name}",
        html=code_email_html(code, project_name),
        smtp_from=s['from'],
    )

async def send_activation_email(email: str, sub_url: str, expiry: str) -> bool:
    s = smtp_settings()
    project_name = await get_setting('project_name', 'VPN')
    return await send_email(
        to=email,
        subject=f"✅ Подписка {project_name} активирована",
        html=subscription_activated_html(sub_url, expiry, project_name),
        smtp_from=s['from'],
    )


# ─── Сессии (простые, на основе signed cookie) ───────────────────────────────
_session_secret_env = os.getenv('WEBSITE_SESSION_SECRET', '')
SESSION_SECRET = _session_secret_env if _session_secret_env else secrets.token_hex(32)

def _sign(value: str) -> str:
    import hmac, hashlib
    sig = hmac.new(SESSION_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()
    return f"{value}.{sig}"

def _verify(signed: str) -> str | None:
    import hmac, hashlib
    if '.' not in signed:
        return None
    value, sig = signed.rsplit('.', 1)
    expected = hmac.new(SESSION_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()
    return value if hmac.compare_digest(sig, expected) else None

def get_session_email(request: Request) -> str | None:
    cookie = request.cookies.get('ws')
    return _verify(cookie) if cookie else None

def _is_https(request: Request) -> bool:
    proto = (request.headers.get('x-forwarded-proto') or request.url.scheme or '')
    return proto.split(',')[0].strip().lower() == 'https'


def _cookie_flags(request: Request) -> dict:
    return {'httponly': True, 'samesite': 'lax', 'secure': _is_https(request), 'path': '/'}


def set_session(response: Response, email: str, request: Request):
    response.set_cookie('ws', _sign(email), max_age=30 * 24 * 3600, **_cookie_flags(request))


def clear_session(response: Response, request: Request):
    response.delete_cookie('ws', **_cookie_flags(request))


def _is_localhost_request(request: Request) -> bool:
    """Только прямой loopback. X-Forwarded-For не смотрим: его можно подставить снаружи."""
    remote_host = request.client.host if request.client else ''
    return remote_host in ('REDACTED_CONFIG_VALUE', '::1', 'localhost')


def is_portal_session(session_id: str | None) -> bool:
    return bool(session_id and session_id.startswith('portal:'))


async def session_telegram_id(session_id: str | None) -> int | None:
    """Telegram ID из полной или portal-сессии (None если не разобрать)."""
    if not session_id:
        return None
    if is_portal_session(session_id):
        try:
            return int(session_id[7:])
        except (ValueError, TypeError):
            return None
    user = await get_user_from_session(session_id)
    if user and user.get('telegram_id') is not None:
        try:
            return int(user['telegram_id'])
        except (ValueError, TypeError):
            return None
    return None


async def redirect_if_full_session_for_portal(
    request: Request, portal_tg_id: int, *, target: str = '/cabinet',
) -> RedirectResponse | None:
    """Если уже полный вход для того же пользователя — не понижаем до portal."""
    existing = get_session_email(request)
    if not existing or is_portal_session(existing):
        return None
    existing_tg = await session_telegram_id(existing)
    if existing_tg is not None and existing_tg == portal_tg_id:
        return RedirectResponse(target, status_code=302)
    return None

# ─── Telegram Login ───────────────────────────────────────────────────────────
_BOT_TOKEN    = ''   # заполняется при старте в lifespan из БД или .env
_BOT_USERNAME = os.getenv('BOT_USERNAME', '').strip()  # без @, legacy widget
_TELEGRAM_OIDC_CLIENT_ID     = os.getenv('TELEGRAM_OIDC_CLIENT_ID', '').strip()
_TELEGRAM_OIDC_CLIENT_SECRET = os.getenv('TELEGRAM_OIDC_CLIENT_SECRET', '').strip()
_TELEGRAM_OIDC_ENABLED = bool(_TELEGRAM_OIDC_CLIENT_ID and _TELEGRAM_OIDC_CLIENT_SECRET)
_TELEGRAM_WIDGET_ENABLED = bool(_BOT_USERNAME) and not _TELEGRAM_OIDC_ENABLED

# ─── Feature flags ────────────────────────────────────────────────────────────
# WEBSITE_DEVICES_ENABLED=1 — включить раздел "Мои устройства" в кабинете
_DEVICES_ENABLED = os.getenv('WEBSITE_DEVICES_ENABLED', '0').strip() == '1'

# Google OAuth — включается только если заданы оба ключа
_GOOGLE_CLIENT_ID     = os.getenv('GOOGLE_CLIENT_ID', '').strip()
_GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET', '').strip()
_GOOGLE_ENABLED       = bool(_GOOGLE_CLIENT_ID and _GOOGLE_CLIENT_SECRET)

# Yandex OAuth — включается только если заданы оба ключа
_YANDEX_CLIENT_ID     = os.getenv('YANDEX_CLIENT_ID', '').strip()
_YANDEX_CLIENT_SECRET = os.getenv('YANDEX_CLIENT_SECRET', '').strip()
_YANDEX_ENABLED       = bool(_YANDEX_CLIENT_ID and _YANDEX_CLIENT_SECRET)

def verify_telegram_auth(data: dict) -> bool:
    """Проверяет подпись от Telegram Login Widget. Возвращает False при любой ошибке."""
    if not _BOT_TOKEN:
        return False
    received_hash = data.get('hash', '')
    if not received_hash:
        return False
    # auth_date не старше 1 часа
    try:
        if time.time() - int(data.get('auth_date', 0)) > 3600:
            return False
    except (ValueError, TypeError):
        return False
    # Строка для проверки: key=value\n... (отсортировано, без hash)
    check_fields = {k: v for k, v in data.items() if k != 'hash'}
    check_string = '\n'.join(f'{k}={v}' for k, v in sorted(check_fields.items()))
    secret_key = hashlib.sha256(_BOT_TOKEN.encode()).digest()
    computed = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, received_hash)


def _public_callback_url(request: Request, path: str) -> str:
    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host = request.headers.get('x-forwarded-host', request.headers.get('host', request.url.netloc))
    return f'{scheme}://{host}{path}'


def _auth_template_kw(**extra) -> dict:
    """Общий контекст для auth.html (OAuth-кнопки, виджет Telegram)."""
    ctx = {
        'google_enabled': _GOOGLE_ENABLED,
        'yandex_enabled': _YANDEX_ENABLED,
        'telegram_oidc_enabled': _TELEGRAM_OIDC_ENABLED,
        'bot_username': _BOT_USERNAME if _TELEGRAM_WIDGET_ENABLED else '',
    }
    ctx.update(extra)
    return ctx


def _store_telegram_oidc_pkce(response: Response, state: str, verifier: str, request: Request) -> None:
    response.set_cookie('_tgoidc', _sign(f'{state}:{verifier}'), max_age=600, **_cookie_flags(request))


def _load_telegram_oidc_verifier(request: Request, state: str) -> str | None:
    cookie = request.cookies.get('_tgoidc', '')
    raw = _verify(cookie) if cookie else None
    if not raw or ':' not in raw:
        return None
    saved_state, verifier = raw.split(':', 1)
    if not secrets.compare_digest(saved_state, state):
        return None
    return verifier


# ─── App ─────────────────────────────────────────────────────────────────────
def _build_tailwind():
    """Собирает Tailwind CSS при старте. Не блокирует запуск если не установлен."""
    import subprocess, sys
    try:
        # Ищем tailwindcss рядом с текущим python (в том же venv/bin)
        tw = os.path.join(os.path.dirname(sys.executable), 'tailwindcss')
        input_css  = os.path.join(script_dir, 'input.css')
        output_css = os.path.join(script_dir, 'static', 'style.css')
        if not os.path.exists(input_css):
            logging.warning('[TAILWIND] input.css не найден, пропускаем сборку')
            return
        result = subprocess.run(
            [tw, '-i', input_css, '-o', output_css, '--minify'],
            capture_output=True, text=True, timeout=60,
            cwd=script_dir  # tailwind должен найти tailwind.config.js в папке website/
        )
        if result.returncode == 0:
            css_size = os.path.getsize(output_css) if os.path.exists(output_css) else 0
            logging.info(f'[TAILWIND] style.css успешно собран ({css_size // 1024} KB)')
        else:
            logging.error(f'[TAILWIND] Ошибка сборки: {result.stderr[:300]}')
    except FileNotFoundError:
        logging.warning('[TAILWIND] tailwindcss не найден в venv — пропускаем (pip install pytailwindcss)')
    except Exception as e:
        logging.error(f'[TAILWIND] Неожиданная ошибка: {e}')

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _BOT_TOKEN
    _build_tailwind()
    await db_helpers.init_db()
    # Загружаем токен бота: сначала .env, потом БД
    _BOT_TOKEN = os.getenv('REDACTED_CONFIG_VALUE', '').strip() or (await get_setting('bot_token', ''))
    if _BOT_TOKEN:
        logging.info('[TG-AUTH] REDACTED_CONFIG_VALUE загружен')
    else:
        logging.warning('[TG-AUTH] REDACTED_CONFIG_VALUE не найден — legacy-виджет Telegram недоступен')
    if _TELEGRAM_OIDC_ENABLED:
        logging.info('[TG-OIDC] Telegram OpenID Connect включён')
    elif _TELEGRAM_WIDGET_ENABLED:
        logging.info('[TG-AUTH] Legacy Telegram Login Widget включён (BOT_USERNAME)')
    yield

app = FastAPI(title="VPN Website", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.middleware('http')
async def portal_session_locked(request: Request, call_next):
    """Вход в полный аккаунт — только после выхода из ограниченного кабинета."""
    path = request.url.path or '/'
    locked = path == '/' or path == '/auth' or (
        path.startswith('/auth/')
        and not path.startswith('/auth/magic/')
        and path != '/auth/logout'
    )
    if locked and is_portal_session(get_session_email(request)):
        if request.method == 'POST' and path.startswith('/auth/telegram'):
            return JSONResponse({'ok': True, 'redirect': '/auth/logout'})
        return RedirectResponse('/auth/logout', status_code=302)
    return await call_next(request)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    # API-роуты и JSON-запросы — отдаём JSON
    if request.url.path.startswith('/api/') or 'application/json' in request.headers.get('accept', ''):
        return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
    try:
        project_name = await get_setting('project_name', 'VPN')
    except Exception:
        project_name = 'VPN'
    try:
        bot_username = await get_setting('bot_username', '')
    except Exception:
        bot_username = ''
    try:
        support_link = public_support_url(await get_setting('support_link', ''))
    except Exception:
        support_link = ''
    try:
        email = get_session_email(request) or ''
    except Exception:
        email = ''
    error_titles = {
        404: 'Страница не найдена',
        403: 'Доступ запрещён',
        500: 'Ошибка сервера',
    }
    error_messages = {
        404: 'Такой страницы не существует. Возможно, ссылка устарела или была удалена.',
        403: 'У вас нет доступа к этой странице.',
        500: 'Что-то пошло не так. Попробуйте позже.',
    }
    try:
        return templates.TemplateResponse(
            request=request,
            name='error.html',
            context={
                'project_name': project_name,
                'bot_username': bot_username,
                'email': email,
                'is_authenticated': bool(email),
                'support_link': support_link,
                'status_code': exc.status_code,
                'error_title': error_titles.get(exc.status_code, f'Ошибка {exc.status_code}'),
                'error_message': error_messages.get(exc.status_code, exc.detail or ''),
            },
            status_code=exc.status_code,
        )
    except Exception as e:
        logging.error(f'[error_handler] TemplateResponse failed: {e}')
        return HTMLResponse(
            f'<h1>{exc.status_code} {error_titles.get(exc.status_code, "Ошибка")}</h1>'
            f'<p>{error_messages.get(exc.status_code, exc.detail or "")}</p>',
            status_code=exc.status_code,
        )

# Убираем заголовок server: uvicorn
@app.middleware("http")
async def remove_server_header(request: Request, call_next):
    response = await call_next(request)
    if "server" in response.headers:
        del response.headers["server"]
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["x-frame-options"] = "DENY"
    path = (request.url.path or '').lower()
    if path == '/sw.js':
        response.headers['Cache-Control'] = 'no-cache, no-store'
    elif path.startswith('/static/'):
        if request.query_params.get('v'):
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        else:
            response.headers['Cache-Control'] = 'no-cache, must-revalidate'
    elif path != '/manifest.json' and 'cache-control' not in {k.lower() for k in response.headers}:
        response.headers['Cache-Control'] = 'no-cache'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response
app.mount("/static", StaticFiles(directory=os.path.join(script_dir, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(script_dir, "templates"))

# Глобальные переменные для всех шаблонов (из env)
_default_theme = os.getenv('DEFAULT_THEME', 'light').strip().lower()
if _default_theme not in ('light', 'dark'):
    _default_theme = 'light'


# Пробный период для новых регистраций через сайт (0 = выключено)
_TRIAL_DAYS = int(os.getenv('TRIAL_DAYS', '0') or '0')
_BOT_INTERNAL_URL = os.getenv('BOT_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
_MOSCOW_TZ = pytz.timezone('Europe/Moscow')


def format_iso_msk(iso_value: str | None, fmt: str = '%d.%m.%Y') -> str:
    """Парсит ISO UTC (или naive UTC) и форматирует в московском времени."""
    if not iso_value:
        return '—'
    raw = str(iso_value).strip()
    if not raw:
        return '—'
    try:
        dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_MOSCOW_TZ).strftime(fmt)
    except Exception:
        return raw[:10] if len(raw) >= 10 else raw


_RU_MONTHS_SHORT = ('янв', 'фев', 'мар', 'апр', 'май', 'июн',
                    'июл', 'авг', 'сен', 'окт', 'ноя', 'дек')


def _parse_utc(iso_value: str | None):
    """ISO (UTC/naive-UTC) → aware datetime или None."""
    if not iso_value:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_value).strip().replace('Z', '+00:00'))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except Exception:
        return None


_HTML_TAG_RE = re.compile(r'<[^>]+>')


def _strip_html(text: str) -> str:
    return _HTML_TAG_RE.sub('', text or '').strip()


def _portal_person_label(user: dict | None) -> tuple[str, str]:
    """Имя для ограниченного кабинета: имя из Telegram, затем @username."""
    if not user:
        return 'Пользователь', ''
    tid = str(user.get('telegram_id') or '').strip()
    first = (user.get('username') or '').strip()
    handle = (user.get('real_username') or '').strip().lstrip('@')
    if first and first != tid:
        tag = f'@{handle}' if handle and handle.lower() != first.lower() else ''
        return first, tag
    if handle:
        return f'@{handle}', ''
    if len(tid) > 4:
        return f'ID ···{tid[-4:]}', ''
    return 'Пользователь', ''


async def _count_user_devices(client_uuid: str) -> int | None:
    """Сколько устройств сейчас на подписке. None — счётчик не получили."""
    client_uuid = (client_uuid or '').strip()
    if not client_uuid:
        return None
    base = (
        os.getenv('XUIWEB_INTERNAL_URL', '').strip()
        or (await get_setting('xuiweb_internal_url', '')).strip()
        or 'REDACTED_CONFIG_VALUE'
    ).rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=6, verify=False) as client:
            resp = await client.get(f'{base}/devices/{client_uuid}')
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, dict) and data.get('count') is not None:
            return max(0, int(data.get('count') or 0))
        if isinstance(data, dict):
            return len(data.get('devices') or [])
    except Exception:
        logging.warning('[PORTAL] не удалось получить число устройств')
    return None


def _display_person_name(real_username, username, telegram_id) -> str:
    """Человекочитаемое имя для реферала/плательщика (без раскрытия полного ID)."""
    rn = (real_username or '').strip()
    if rn:
        return rn
    un = (username or '').strip()
    if un:
        return un if un.startswith('@') else '@' + un
    tid = str(telegram_id or '').strip()
    if tid:
        return f"ID •••{tid[-4:]}" if len(tid) > 4 else f"ID {tid}"
    return 'Пользователь'


def public_support_url(*candidates: str) -> str:
    """Публичная ссылка поддержки. Пустая / # / закомментированная (# …) — скрыть, без фолбека на бота."""
    for raw in candidates:
        s = str(raw or '').strip()
        if not s or s == '#' or s.startswith('#'):
            continue
        return s
    return ''


templates.env.globals.update({
    'privacy_url':    os.getenv('PRIVACY_URL', ''),
    'terms_url':      os.getenv('TERMS_URL', ''),
    'support_url':    public_support_url(os.getenv('SUPPORT_SITE', ''), os.getenv('SUPPORT_URL', '')),
    'default_theme':  _default_theme,
    'static_v':       STATIC_ASSET_VERSION,
})
templates.env.filters['format_msk'] = format_iso_msk


def tr(request: Request, name: str, status_code: int = 200, **kwargs) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name=name, context=kwargs, status_code=status_code
    )


@app.middleware("http")
async def website_maintenance_middleware(request: Request, call_next):
    """При bot_maintenance_enabled=1 показываем заглушку на сайте."""
    path = request.url.path or '/'
    if is_maintenance_exempt_path(path):
        return await call_next(request)
    if not await is_maintenance_enabled(get_setting):
        return await call_next(request)

    wants_json = (
        path.startswith('/api/')
        or path.startswith('/pay/')
        or 'application/json' in (request.headers.get('accept') or '').lower()
        or request.headers.get('x-requested-with', '').lower() == 'fetch'
    )
    if wants_json:
        return JSONResponse(
            {'ok': False, 'error': 'maintenance', 'message': MAINTENANCE_MESSAGE},
            status_code=503,
        )

    project_name = await get_setting('project_name', 'VPN')
    return tr(
        request,
        'maintenance.html',
        status_code=503,
        project_name=project_name,
        email=None,
        is_authenticated=False,
    )


async def get_user_from_session(email: str) -> dict | None:
    """Возвращает запись из users по email-сессии, portal:ID или tg:ID-сессии."""
    if not email:
        return None
    if email.startswith('portal:'):
        try:
            tg_id = int(email[7:])
            return await db_one("SELECT * FROM users WHERE telegram_id = ?", (tg_id,))
        except (ValueError, Exception):
            return None
    if email.startswith('tg:'):
        try:
            tg_id = int(email[3:])
            return await db_one("SELECT * FROM users WHERE telegram_id = ?", (tg_id,))
        except (ValueError, Exception):
            return None
    user = await get_web_user_by_email(email)
    if not user:
        # Пользователь бота с привязанным email — ищем по email в таблице users
        user = await db_one("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email,))
    return user


@app.post("/internal/mint-portal-token")
async def internal_mint_portal_token(request: Request):
    """Внутренний API: минт/продление portal magic-токена (только loopback)."""
    if not _is_localhost_request(request):
        return JSONResponse({'ok': False, 'error': 'Access denied'}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({'ok': False, 'error': 'Invalid JSON'}, status_code=400)

    telegram_id = data.get('telegram_id')
    client_uuid = (data.get('uuid') or data.get('client_uuid') or '').strip()
    try:
        telegram_id = int(telegram_id)
    except (TypeError, ValueError):
        return JSONResponse({'ok': False, 'error': 'Invalid telegram_id'}, status_code=400)

    user = await db_one("SELECT telegram_id, is_blocked FROM users WHERE telegram_id = ?", (telegram_id,))
    if not user:
        return JSONResponse({'ok': False, 'error': 'User not found'}, status_code=404)
    if int(user.get('is_blocked') or 0) == 1:
        return JSONResponse({'ok': False, 'error': 'User blocked'}, status_code=403)

    token = await mint_or_refresh_subscription_portal_token(telegram_id, client_uuid)
    if not token:
        return JSONResponse({'ok': False, 'error': 'Mint failed'}, status_code=500)
    await cleanup_subscription_portal_tokens()
    return JSONResponse({'ok': True, 'token': token})


# ─── Маршруты ─────────────────────────────────────────────────────────────────

@app.get("/manifest.json")
async def manifest():
    project_name = await get_setting('project_name', 'VPN')
    return JSONResponse({
        "name": project_name,
        "short_name": project_name,
        "description": f"Личный кабинет {project_name}",
        "start_url": "/cabinet",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#ffffff",
        "theme_color": "#000000",
        "icons": [
            {"src": f"/static/icon.svg?v={STATIC_ASSET_VERSION}", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
            {"src": f"/static/icon.png?v={STATIC_ASSET_VERSION}", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }, headers={"Cache-Control": "public, max-age=3600"})

@app.get("/sw.js")
async def service_worker():
    sw_code = f"""
const CACHE = 'vpn-v{STATIC_ASSET_VERSION}';
const PRECACHE = ['/static/qrcode.min.js?v={STATIC_ASSET_VERSION}'];
self.addEventListener('install', e => {{
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
}});
self.addEventListener('activate', e => {{
  e.waitUntil(
    caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => clients.claim())
  );
}});
self.addEventListener('fetch', e => {{
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);
  if (!url.pathname.startsWith('/static/')) return;
  if (/\\.(svg|png|jpe?g|webp|gif|ico)$/i.test(url.pathname)) return;
  e.respondWith(caches.match(e.request).then(r => r || fetch(e.request).then(res => {{
    if (res && res.ok) {{
      const clone = res.clone();
      caches.open(CACHE).then(c => c.put(e.request, clone));
    }}
    return res;
  }})));
}});
"""
    return Response(sw_code.strip(), media_type="application/javascript",
                    headers={"Cache-Control": "no-cache, no-store"})

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    project_name = await get_setting('project_name', 'VPN')
    app_ios         = await get_setting('app_link_ios')
    app_ios_global  = await get_setting('app_link_ios_global', '')
    app_android     = await get_setting('app_link_android')
    app_android_apk = await get_setting('app_link_android_apk', '')
    bot_username = await get_setting('bot_username')
    support_link = public_support_url(await get_setting('support_link', ''))
    email = get_session_email(request)
    resp = tr(request, "index.html",
        project_name=project_name,
        app_ios=app_ios,
        app_ios_global=app_ios_global,
        app_android=app_android,
        app_android_apk=app_android_apk,
        bot_username=bot_username,
        support_link=support_link,
        email=email,
    )
    # Сохраняем реферальный код из ?ref= в cookie на 30 дней
    # Поддерживаем два формата: ?ref=12345678 (telegram_id) и ?ref=par_ABCDEF (партнёрский код)
    ref = request.query_params.get('ref', '').strip()[:64]  # не более 64 символов
    if ref and not request.cookies.get('ref'):
        if (ref.isdigit() and len(ref) <= 20) or (ref.startswith('par_') and 4 < len(ref) <= 36):
            resp.set_cookie('ref', ref, max_age=30 * 24 * 3600, **_cookie_flags(request))
    return resp


# ── Документы ────────────────────────────────────────────────────────────────



# ── Auth ──────────────────────────────────────────────────────────────────────

def _captcha_mode() -> tuple[str, str]:
    """Какая капча на входе. Яндекс, если задан его секрет, иначе dCAPTCHA."""
    ya_site = os.getenv('YANDEX_CAPTCHA_SITE_KEY', '').strip()
    ya_secret = os.getenv('YANDEX_CAPTCHA_SECRET_KEY', '').strip()
    if ya_secret:
        return 'yandex', ya_site
    ddg_site = os.getenv('DDG_CAPTCHA_SITE_KEY', '').strip()
    ddg_key = os.getenv('DDG_CAPTCHA_PRIVATE_KEY', '').strip()
    if ddg_site and ddg_key:
        return 'ddg', ddg_site
    if ya_site:
        return 'yandex', ya_site
    return '', ''


def _captcha_template_kw() -> dict:
    mode, site_key = _captcha_mode()
    return {'captcha_provider': mode, 'captcha_site_key': site_key}


async def _verify_ddg_captcha(token: str, private_key: str) -> tuple[bool, str]:
    """Проверка ddg-captcha-token через siteverify. Секрет в ответ и логи не попадает."""
    please = "Пожалуйста, пройдите проверку на робота."
    unavailable = "Сервис проверки временно недоступен. Попробуйте через минуту."
    if not token or not private_key:
        return False, please
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
        ) as hc:
            r = await hc.post(
                'https://captcha.ddos-guard.net/siteverify',
                json={'response': token, 'private_key': private_key},
            )
    except httpx.TimeoutException:
        logging.warning("[CAPTCHA] Таймаут запроса к dCAPTCHA")
        return False, unavailable
    except Exception as e:
        logging.warning(f"[CAPTCHA] dCAPTCHA: {type(e).__name__}")
        return False, unavailable
    if r.status_code != 200:
        logging.warning(f"[CAPTCHA] dCAPTCHA вернула {r.status_code}")
        return False, unavailable
    try:
        data = r.json()
    except Exception:
        logging.warning("[CAPTCHA] dCAPTCHA вернула не JSON")
        return False, unavailable
    if isinstance(data, dict) and data.get('success') is True:
        return True, ''
    codes = data.get('error-codes') if isinstance(data, dict) else None
    logging.info(f"[CAPTCHA] dCAPTCHA не пройдена: {codes}")
    return False, please


@app.get("/auth", response_class=HTMLResponse)
async def auth_page(request: Request):
    session_email = get_session_email(request)
    project_name = await get_setting('project_name', 'VPN')
    # Полная сессия (email / Telegram) — уже авторизован, сразу в кабинет.
    if session_email and not is_portal_session(session_email):
        return RedirectResponse("/cabinet")
    # Портальная (ограниченная) сессия — показываем форму входа, чтобы можно было
    # авторизоваться в полный аккаунт, и баннер с возможностью выйти.
    portal_notice = is_portal_session(session_email)
    return tr(request, "auth.html", project_name=project_name, sent=False,
              portal_notice=portal_notice,
              **_captcha_template_kw(), **_auth_template_kw())


@app.post("/auth/send", response_class=HTMLResponse)
async def auth_send(request: Request):
    form = await request.form()
    email = (form.get('email') or '').strip().lower()
    project_name = await get_setting('project_name', 'VPN')
    captcha_mode, captcha_site_key = _captcha_mode()
    captcha_kw = {'captcha_provider': captcha_mode, 'captcha_site_key': captcha_site_key}

    if captcha_mode == 'ddg':
        captcha_ok, captcha_error = await _verify_ddg_captcha(
            (form.get('ddg-captcha-token') or '').strip(),
            os.getenv('DDG_CAPTCHA_PRIVATE_KEY', '').strip(),
        )
        if not captcha_ok:
            return tr(request, "auth.html", project_name=project_name, step='email',
                error=captcha_error, **captcha_kw, **_auth_template_kw())
    elif captcha_mode == 'yandex':
        captcha_secret = os.getenv('YANDEX_CAPTCHA_SECRET_KEY', '').strip()
    else:
        captcha_secret = ''

    # ── Проверка Yandex SmartCaptcha (если ключи заданы) ──────────────────────
    if captcha_mode == 'yandex' and captcha_secret:
        token = (form.get('smart-token') or '').strip()
        client_ip = (
            request.headers.get('x-real-ip') or
            request.headers.get('x-forwarded-for', '').split(',')[0].strip() or
            (request.client.host if request.client else '')
        )
        captcha_ok = False
        captcha_error = "Пожалуйста, пройдите проверку на робота."

        if token:
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
                ) as hc:
                    r = await hc.get(
                        'https://smartcaptcha.yandexcloud.net/validate',
                        params={'secret': captcha_secret, 'token': token, 'ip': client_ip}
                    )
                    if r.status_code == 200:
                        captcha_ok = r.json().get('status') == 'ok'
                    else:
                        logging.warning(f"[CAPTCHA] Яндекс вернул {r.status_code}")
            except httpx.TimeoutException:
                logging.warning("[CAPTCHA] Таймаут запроса к Яндексу")
                captcha_error = "Сервис проверки временно недоступен. Попробуйте через минуту."
            except Exception as e:
                logging.warning(f"[CAPTCHA] Ошибка: {e}")
                captcha_error = "Сервис проверки временно недоступен. Попробуйте через минуту."
        # Fail-closed: при любой ошибке или отсутствии токена — блокируем
        if not captcha_ok:
            return tr(request, "auth.html", project_name=project_name, step='email',
                error=captcha_error, **captcha_kw, **_auth_template_kw())
    # ──────────────────────────────────────────────────────────────────────────

    if not email or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
        return tr(request, "auth.html", project_name=project_name, step='email',
            error="Введите корректный email", **captcha_kw, **_auth_template_kw())

    admin_email = os.getenv('WEBSITE_ADMIN_EMAIL', '').strip().lower()
    if not (admin_email and email == admin_email):
        wc_cfg = await get_website_cabinet_config()
        if not is_email_domain_allowed(
            email, wc_cfg, user_already_exists=await email_registered_in_db(email),
        ):
            return tr(request, "auth.html", project_name=project_name, step='email',
                error=EMAIL_DOMAIN_REJECT_MESSAGE, **captcha_kw, **_auth_template_kw())

    # Лимит отправок кода: не более 3 за 15 минут на один email
    if not await check_send_attempts(email, max_sends=3):
        return tr(request, "auth.html", project_name=project_name, step='email',
            **captcha_kw,
            error="Слишком много запросов кода для этого адреса. Подождите 15 минут.",
            **_auth_template_kw())

    user = await get_web_user_by_email(email)

    # Проверка блокировки до отправки кода
    if user:
        _check = await db_one("SELECT is_blocked FROM users WHERE telegram_id = ?", (user['telegram_id'],))
        if _check and int(_check.get('is_blocked') or 0) == 1:
            return tr(request, "auth.html", project_name=project_name, step='email',
                error="Доступ ограничен. Обратитесь в поддержку.",
                **captcha_kw, **_auth_template_kw())

    # Пользователь создаётся только после подтверждения кода (в verify-code)
    # Реф-cookie сохраняем в токен — передадим при верификации
    ref_cookie = request.cookies.get('ref', '').strip()[:64]

    # Секретный email: вход без кода
    if admin_email and email == admin_email:
        response = RedirectResponse("/cabinet", status_code=302)
        set_session(response, email, request)
        return response

    # Генерируем 6-значный код (15 минут), сохраняем ref_cookie для использования при верификации
    code = f"{secrets.randbelow(1000000):06d}"
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    await save_web_auth_token(email, code, expires_at, ref_cookie=ref_cookie)
    await cleanup_web_auth_tokens()

    async def _send():
        try:
            await asyncio.wait_for(send_code_email(email, code), timeout=20)
        except Exception as e:
            logging.error(f"[AUTH] Ошибка отправки кода: {e}")
    asyncio.create_task(_send())

    return tr(request, "auth.html", project_name=project_name, step='code', email=email)


@app.post("/auth/verify-code", response_class=HTMLResponse)
async def auth_verify_code(request: Request):
    form = await request.form()
    email = (form.get('email') or '').strip().lower()
    code  = (form.get('code') or '').strip()
    project_name = await get_setting('project_name', 'VPN')

    # Проверяем лимит попыток (5 за 15 минут)
    if not await check_code_attempts(email, max_attempts=5):
        return tr(request, "auth.html", project_name=project_name, step='code', email=email,
            error="Слишком много неверных попыток. Запросите новый код через 15 минут.")

    result = await consume_web_auth_token(code)
    if not result or result.get('email') != email:
        await increment_code_attempt(email)
        return tr(request, "auth.html", project_name=project_name, step='code', email=email,
            error="Неверный или истёкший код. Попробуйте ещё раз.")

    # Код верный — создаём пользователя если его ещё нет (защита от мусора в БД)
    user = await get_web_user_by_email(email)
    if not user:
        if await email_registered_in_db(email):
            user = await db_one("SELECT * FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1", (email,))
        else:
            wc_cfg = await get_website_cabinet_config()
            if not is_email_domain_allowed(email, wc_cfg, user_already_exists=False):
                return tr(request, "auth.html", project_name=project_name, step='code', email=email,
                    error=EMAIL_DOMAIN_REJECT_MESSAGE)
    if not user:
        new_uid = await create_web_user(email)
        # Привязываем реферера из сохранённого ref_cookie
        ref_cookie = result.get('ref_cookie', '').strip()[:64]
        if ref_cookie:
            try:
                if ref_cookie.isdigit() and len(ref_cookie) <= 20:
                    ref_uid = int(ref_cookie)
                    if ref_uid != new_uid:
                        referrer = await db_helpers.get_user(ref_uid)
                        if referrer:
                            await db_helpers.set_invited_by_with_method(new_uid, ref_uid, 'referral')
                            logging.info(f"[REF] {new_uid} приглашён {ref_uid} method=referral")
                elif ref_cookie.startswith('par_') and 4 < len(ref_cookie) <= 36:
                    partner_code = ref_cookie[4:]
                    partner = await db_one(
                        "SELECT telegram_id FROM users WHERE partner_ref_code = ?", (partner_code,)
                    )
                    if partner and partner['telegram_id'] != new_uid:
                        await db_helpers.set_invited_by_with_method(new_uid, partner['telegram_id'], 'partner')
                        logging.info(f"[REF] {new_uid} → партнёр {partner['telegram_id']} ✓")
            except Exception as e:
                logging.warning(f"[REF] Ошибка привязки реферала: {e}", exc_info=True)
        # Пробный период: отправляем запрос боту по loopback
        _actual_trial_days = 0
        if _TRIAL_DAYS > 0:
            try:
                async with httpx.AsyncClient(timeout=10) as _hc:
                    _tr = await _hc.post(
                        f'{_BOT_INTERNAL_URL}/api/grant-trial',
                        json={'user_id': new_uid},
                    )
                if _tr.status_code == 200:
                    _actual_trial_days = _tr.json().get('trial_days', _TRIAL_DAYS)
                    logging.info(f"[TRIAL] Пробный период выдан user={new_uid}, дней={_actual_trial_days}")
                else:
                    logging.warning(f"[TRIAL] Бот вернул {_tr.status_code}: {_tr.text[:200]}")
            except Exception as _te:
                logging.warning(f"[TRIAL] Не удалось запросить триал у бота: {_te}")

    _show_welcome = _TRIAL_DAYS > 0 and not user and _actual_trial_days > 0
    cabinet_url = f"/cabinet?welcome=1&trial_days={_actual_trial_days}" if _show_welcome else "/cabinet"
    response = RedirectResponse(cabinet_url, status_code=302)
    set_session(response, email, request)
    return response


@app.get("/auth/magic/{token}", response_class=HTMLResponse)
async def auth_magic_link(token: str, request: Request):
    """
    Вход по magic-link.

    1) Portal-токен (Happ/subpage) → ограниченный кабинет без email.
    2) Email-токен из Telegram-бота → полный кабинет (peek, не consume).
    """
    portal_info = await peek_subscription_portal_token(token)
    if portal_info:
        tg_id = int(portal_info['telegram_id'])
        blocked = await db_one("SELECT is_blocked FROM users WHERE telegram_id = ?", (tg_id,))
        if blocked and int(blocked.get('is_blocked') or 0) == 1:
            return RedirectResponse("/auth")
        keep_full = await redirect_if_full_session_for_portal(request, tg_id)
        if keep_full:
            return keep_full
        await touch_subscription_portal_token(token)
        response = RedirectResponse(f"/cabinet?m={token}", status_code=302)
        set_session(response, f"portal:{tg_id}", request)
        return response

    token_info = await peek_web_auth_token(token)
    if not token_info:
        return RedirectResponse("/auth")
    email = (token_info.get('email') or '').strip()
    if not email:
        return RedirectResponse("/auth")

    # Проверяем блокировку
    user = await get_web_user_by_email(email)
    if user:
        _check = await db_one("SELECT is_blocked FROM users WHERE telegram_id = ?", (user['telegram_id'],))
        if _check and int(_check.get('is_blocked') or 0) == 1:
            return RedirectResponse("/auth")

    # Редирект в кабинет с токеном в URL — Telegram передаст этот URL
    # в Safari/Chrome при «Открыть в браузере», и тот зайдёт по тому же токену.
    response = RedirectResponse(f"/cabinet?m={token}", status_code=302)
    set_session(response, email, request)
    return response


async def _finalize_telegram_login(
    request: Request,
    tg_id: int,
    *,
    username: str = '',
    first_name: str = '',
    as_redirect: bool = False,
) -> Response:
    """Общая логика входа через Telegram (legacy widget и OIDC)."""
    blocked = await db_one("SELECT is_blocked FROM users WHERE telegram_id = ?", (tg_id,))
    if blocked and int(blocked.get('is_blocked') or 0) == 1:
        if as_redirect:
            return tr(
                request, 'auth.html',
                project_name=await get_setting('project_name', 'VPN'),
                error='Доступ заблокирован',
                captcha_site_key='',
                **_auth_template_kw(),
            )
        return JSONResponse({'ok': False, 'error': 'Доступ заблокирован'}, status_code=403)

    existing = await db_one("SELECT telegram_id FROM users WHERE telegram_id = ?", (tg_id,))
    is_new_user = existing is None

    await db_helpers.ensure_tg_user_exists(tg_id, username=username, first_name=first_name)

    if is_new_user:
        ref_cookie = request.cookies.get('ref', '').strip()[:64]
        if ref_cookie:
            try:
                if ref_cookie.isdigit() and len(ref_cookie) <= 20:
                    ref_uid = int(ref_cookie)
                    if ref_uid != tg_id:
                        referrer = await db_helpers.get_user(ref_uid)
                        if referrer:
                            await db_helpers.set_invited_by_with_method(tg_id, ref_uid, 'referral')
                            logging.info(f"[REF] tg-auth {tg_id} приглашён {ref_uid} method=referral")
                elif ref_cookie.startswith('par_') and 4 < len(ref_cookie) <= 36:
                    partner_code = ref_cookie[4:]
                    partner = await db_one(
                        "SELECT telegram_id FROM users WHERE partner_ref_code = ?", (partner_code,)
                    )
                    if partner and partner['telegram_id'] != tg_id:
                        await db_helpers.set_invited_by_with_method(tg_id, partner['telegram_id'], 'partner')
                        logging.info(f"[REF] tg-auth {tg_id} → партнёр {partner['telegram_id']} ✓")
            except Exception as e:
                logging.warning(f"[REF] tg-auth: ошибка привязки реферала: {e}")

    _actual_trial_days = 0
    if is_new_user and _TRIAL_DAYS > 0:
        try:
            async with httpx.AsyncClient(timeout=10) as _hc:
                _tr = await _hc.post(
                    f'{_BOT_INTERNAL_URL}/api/grant-trial',
                    json={'user_id': tg_id},
                )
            if _tr.status_code == 200:
                _actual_trial_days = _tr.json().get('trial_days', _TRIAL_DAYS)
                logging.info(f"[TRIAL] Telegram: пробный период выдан user={tg_id}, дней={_actual_trial_days}")
            else:
                logging.warning(f"[TRIAL] Telegram: бот вернул {_tr.status_code}")
        except Exception as _te:
            logging.warning(f"[TRIAL] Telegram: не удалось запросить триал: {_te}")

    user_row = await db_one("SELECT email, username FROM users WHERE telegram_id = ?", (tg_id,))
    email_val = (user_row or {}).get('email', '') or ''
    session_id = email_val if (email_val and not email_val.startswith('tg:')) else f'tg:{tg_id}'

    _show_welcome = _TRIAL_DAYS > 0 and is_new_user and _actual_trial_days > 0
    redirect_url = f"/cabinet?welcome=1&trial_days={_actual_trial_days}" if _show_welcome else "/cabinet"
    logging.info(f"[TG-AUTH] Успешный вход: telegram_id={tg_id} is_new={is_new_user}")

    if as_redirect:
        response = RedirectResponse(redirect_url, status_code=302)
    else:
        response = JSONResponse({'ok': True, 'redirect': redirect_url})
    set_session(response, session_id, request)
    return response


@app.get("/auth/telegram")
async def auth_telegram_oidc_start(request: Request):
    """Старт входа через Telegram OpenID Connect (OAuth 2.0)."""
    if not _TELEGRAM_OIDC_ENABLED:
        raise HTTPException(status_code=404)

    state = secrets.token_urlsafe(16)
    verifier, challenge = generate_pkce_pair()
    redirect_uri = _public_callback_url(request, '/auth/telegram/callback')
    auth_url = build_authorize_url(
        client_id=_TELEGRAM_OIDC_CLIENT_ID,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=challenge,
    )
    response = RedirectResponse(auth_url, status_code=302)
    _store_telegram_oidc_pkce(response, state, verifier, request)
    return response


@app.get("/auth/telegram/callback")
async def auth_telegram_oidc_callback(request: Request):
    """Callback Telegram OIDC: обмен code → id_token, создание сессии."""
    if not _TELEGRAM_OIDC_ENABLED:
        raise HTTPException(status_code=404)

    project_name = await get_setting('project_name', 'VPN')

    def _auth_err(msg: str) -> HTMLResponse:
        return tr(
            request, 'auth.html',
            project_name=project_name,
            error=msg,
            captcha_site_key='',
            **_auth_template_kw(),
        )

    state_param = request.query_params.get('state', '')
    code_verifier = _load_telegram_oidc_verifier(request, state_param) if state_param else None
    if not state_param or not code_verifier:
        return _auth_err('Ошибка безопасности. Попробуйте войти снова.')

    code = request.query_params.get('code', '')
    if not code:
        return _auth_err(request.query_params.get('error_description', 'Авторизация отменена'))

    redirect_uri = _public_callback_url(request, '/auth/telegram/callback')
    try:
        tokens = await exchange_code_for_tokens(
            client_id=_TELEGRAM_OIDC_CLIENT_ID,
            client_secret=_TELEGRAM_OIDC_CLIENT_SECRET,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
        id_token = str(tokens.get('id_token') or '')
        if not id_token:
            raise ValueError('Нет id_token в ответе Telegram')

        claims = verify_id_token(id_token, client_id=_TELEGRAM_OIDC_CLIENT_ID)
        tg_id = telegram_id_from_claims(claims)
        username, first_name = profile_from_claims(claims)
    except Exception as e:
        logging.error(f"[TG-OIDC] Ошибка авторизации: {e}", exc_info=True)
        return _auth_err('Не удалось войти через Telegram. Попробуйте позже.')

    response = await _finalize_telegram_login(
        request, tg_id, username=username, first_name=first_name, as_redirect=True,
    )
    response.delete_cookie('_tgoidc')
    return response


@app.post("/auth/telegram/widget")
async def auth_telegram_widget(request: Request):
    """Вход через legacy Telegram Login Widget (JSON callback от telegram-widget.js)."""
    if not _TELEGRAM_WIDGET_ENABLED:
        return JSONResponse({'ok': False, 'error': 'Виджет Telegram отключён'}, status_code=404)

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({'ok': False, 'error': 'Неверный формат'}, status_code=400)

    if not verify_telegram_auth(data):
        safe_id = str(data.get('id', ''))[:20]
        logging.warning(f"[TG-AUTH] Неверная подпись от id={safe_id}")
        return JSONResponse({'ok': False, 'error': 'Неверная подпись Telegram'}, status_code=403)

    try:
        tg_id = int(data['id'])
    except (KeyError, ValueError, TypeError):
        return JSONResponse({'ok': False, 'error': 'Неверный формат id'}, status_code=400)

    return await _finalize_telegram_login(
        request,
        tg_id,
        username=str(data.get('username') or ''),
        first_name=str(data.get('first_name') or ''),
    )


@app.post("/auth/telegram")
async def auth_telegram_legacy(request: Request):
    """Совместимость: legacy widget постит на /auth/telegram."""
    return await auth_telegram_widget(request)


@app.get("/auth/logout")
async def auth_logout(request: Request):
    # HX-Redirect заставляет htmx делать полный редирект (не partial swap)
    # чтобы nav обновился и показал "Войти" вместо "Кабинет"
    if request.headers.get("hx-request"):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = "/auth"
    else:
        response = RedirectResponse("/auth", status_code=302)
    clear_session(response, request)
    return response


# ── Google OAuth ───────────────────────────────────────────────────────────────

@app.get("/auth/google")
async def auth_google(request: Request):
    """Редирект на страницу авторизации Google."""
    if not _GOOGLE_ENABLED:
        raise HTTPException(status_code=404)
    # CSRF: генерируем state, кладём в cookie на 5 минут
    state = secrets.token_urlsafe(16)
    # Определяем redirect_uri с учётом прокси (https за nginx)
    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host   = request.headers.get('x-forwarded-host', request.headers.get('host', request.url.netloc))
    redirect_uri = f"{scheme}://{host}/auth/google/callback"
    params = {
        'client_id':     _GOOGLE_CLIENT_ID,
        'redirect_uri':  redirect_uri,
        'response_type': 'code',
        'scope':         'openid email profile',
        'state':         state,
        'prompt':        'select_account',
    }
    from urllib.parse import urlencode
    google_url = 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(params)
    response = RedirectResponse(google_url, status_code=302)
    response.set_cookie('_gstate', state, max_age=300, **_cookie_flags(request))
    return response


@app.get("/auth/google/callback")
async def auth_google_callback(request: Request):
    """Обрабатывает ответ от Google, создаёт/находит пользователя и ставит сессию."""
    if not _GOOGLE_ENABLED:
        raise HTTPException(status_code=404)

    project_name = await get_setting('project_name', 'VPN')

    # Проверяем CSRF state
    state_cookie = request.cookies.get('_gstate', '')
    state_param  = request.query_params.get('state', '')
    if not state_cookie or not secrets.compare_digest(state_cookie, state_param):
        return tr(request, "auth.html", project_name=project_name,
                  error="Ошибка безопасности. Попробуйте войти снова.",
                  captcha_site_key='', **_auth_template_kw())

    # Проверяем наличие code
    code = request.query_params.get('code', '')
    if not code:
        error_desc = request.query_params.get('error_description', 'Авторизация отменена')
        return tr(request, "auth.html", project_name=project_name,
                  error=error_desc, captcha_site_key='', **_auth_template_kw())

    # Восстанавливаем redirect_uri (должен точно совпадать с тем что отправляли)
    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host   = request.headers.get('x-forwarded-host', request.headers.get('host', request.url.netloc))
    redirect_uri = f"{scheme}://{host}/auth/google/callback"

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            # Обмен code → tokens
            token_resp = await client.post(
                'https://oauth2.googleapis.com/token',
                data={
                    'code':          code,
                    'client_id':     _GOOGLE_CLIENT_ID,
                    'client_secret': _GOOGLE_CLIENT_SECRET,
                    'redirect_uri':  redirect_uri,
                    'grant_type':    'authorization_code',
                },
            )
            if token_resp.status_code != 200:
                raise ValueError(f"token endpoint {token_resp.status_code}: {token_resp.text[:200]}")
            token_data   = token_resp.json()
            access_token = token_data.get('access_token', '')
            if not access_token:
                raise ValueError("Нет access_token в ответе Google")

            # Получаем данные пользователя
            info_resp = await client.get(
                'https://www.googleapis.com/oauth2/v3/userinfo',
                headers={'Authorization': f'Bearer {access_token}'},
            )
            if info_resp.status_code != 200:
                raise ValueError(f"userinfo {info_resp.status_code}")
            info = info_resp.json()

        google_email = (info.get('email') or '').strip().lower()
        if not google_email:
            raise ValueError("Google не вернул email")

        wc_cfg = await get_website_cabinet_config()
        google_exists = await email_registered_in_db(google_email)
        if not is_email_domain_allowed(
            google_email, wc_cfg, user_already_exists=google_exists,
        ):
            return tr(request, "auth.html", project_name=project_name,
                      error=EMAIL_DOMAIN_REJECT_MESSAGE,
                      captcha_site_key='', **_auth_template_kw())

        # Ищем или создаём пользователя
        user = await get_web_user_by_email(google_email)
        if not user:
            user = await db_one(
                "SELECT * FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1", (google_email,),
            )
        is_new = user is None
        if is_new:
            await create_web_user(google_email)
            user = await get_web_user_by_email(google_email)

        # Пробный период для новых пользователей
        _actual_trial_days = 0
        if is_new and _TRIAL_DAYS > 0 and user:
            try:
                async with httpx.AsyncClient(timeout=10) as _hc:
                    _tr = await _hc.post(
                        f'{_BOT_INTERNAL_URL}/api/grant-trial',
                        json={'user_id': user['telegram_id']},
                    )
                if _tr.status_code == 200:
                    _actual_trial_days = _tr.json().get('trial_days', _TRIAL_DAYS)
                    logging.info(f"[TRIAL] Google: пробный период выдан user={user['telegram_id']}, дней={_actual_trial_days}")
                else:
                    logging.warning(f"[TRIAL] Google: бот вернул {_tr.status_code}")
            except Exception as _te:
                logging.warning(f"[TRIAL] Google: не удалось запросить триал: {_te}")

        # Ставим сессию и редиректим в кабинет
        _show_welcome = _TRIAL_DAYS > 0 and is_new and _actual_trial_days > 0
        cabinet_url = f"/cabinet?welcome=1&trial_days={_actual_trial_days}" if _show_welcome else "/cabinet"
        response = RedirectResponse(cabinet_url, status_code=302)
        set_session(response, google_email, request)
        response.delete_cookie('_gstate')
        return response

    except Exception as e:
        logging.getLogger(__name__).error(f"Google OAuth error: {e}", exc_info=True)
        return tr(request, "auth.html", project_name=project_name,
                  error="Не удалось войти через Google. Попробуйте позже.",
                  captcha_site_key='', **_auth_template_kw())


# ── Yandex OAuth ───────────────────────────────────────────────────────────────

@app.get("/auth/yandex")
async def auth_yandex(request: Request):
    """Редирект на страницу авторизации Яндекс."""
    if not _YANDEX_ENABLED:
        raise HTTPException(status_code=404)
    state = secrets.token_urlsafe(16)
    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host   = request.headers.get('x-forwarded-host', request.headers.get('host', request.url.netloc))
    redirect_uri = f"{scheme}://{host}/auth/yandex/callback"
    from urllib.parse import urlencode
    yandex_url = 'https://oauth.yandex.ru/authorize?' + urlencode({
        'response_type': 'code',
        'client_id':     _YANDEX_CLIENT_ID,
        'redirect_uri':  redirect_uri,
        'state':         state,
        'force_confirm': 'no',
    })
    response = RedirectResponse(yandex_url, status_code=302)
    response.set_cookie('_ystate', state, max_age=300, **_cookie_flags(request))
    return response


@app.get("/auth/yandex/callback")
async def auth_yandex_callback(request: Request):
    """Обрабатывает ответ от Яндекс, создаёт/находит пользователя и ставит сессию."""
    if not _YANDEX_ENABLED:
        raise HTTPException(status_code=404)

    project_name = await get_setting('project_name', 'VPN')

    def _err(msg: str):
        return tr(request, "auth.html", project_name=project_name, error=msg,
                  captcha_site_key='', **_auth_template_kw())

    # Проверяем CSRF state
    state_cookie = request.cookies.get('_ystate', '')
    state_param  = request.query_params.get('state', '')
    if not state_cookie or not secrets.compare_digest(state_cookie, state_param):
        return _err("Ошибка безопасности. Попробуйте войти снова.")

    code = request.query_params.get('code', '')
    if not code:
        return _err(request.query_params.get('error_description', 'Авторизация отменена'))

    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host   = request.headers.get('x-forwarded-host', request.headers.get('host', request.url.netloc))
    redirect_uri = f"{scheme}://{host}/auth/yandex/callback"

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            # Обмен code → token
            token_resp = await client.post(
                'https://oauth.yandex.ru/token',
                data={
                    'grant_type':   'authorization_code',
                    'code':         code,
                    'client_id':    _YANDEX_CLIENT_ID,
                    'client_secret': _YANDEX_CLIENT_SECRET,
                    'redirect_uri': redirect_uri,
                },
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
            )
            if token_resp.status_code != 200:
                raise ValueError(f"token {token_resp.status_code}: {token_resp.text[:200]}")
            access_token = token_resp.json().get('access_token', '')
            if not access_token:
                raise ValueError("Нет access_token в ответе Яндекс")

            # Получаем данные пользователя
            info_resp = await client.get(
                'https://login.yandex.ru/info',
                params={'format': 'json'},
                headers={'Authorization': f'OAuth {access_token}'},
            )
            if info_resp.status_code != 200:
                raise ValueError(f"info {info_resp.status_code}")
            info = info_resp.json()

        # Яндекс может вернуть default_email или emails[]
        yandex_email = (
            info.get('default_email') or
            (info.get('emails') or [''])[0]
        ).strip().lower()
        if not yandex_email:
            raise ValueError("Яндекс не вернул email")

        wc_cfg = await get_website_cabinet_config()
        yandex_exists = await email_registered_in_db(yandex_email)
        if not is_email_domain_allowed(
            yandex_email, wc_cfg, user_already_exists=yandex_exists,
        ):
            return tr(request, "auth.html", project_name=project_name,
                      error=EMAIL_DOMAIN_REJECT_MESSAGE,
                      captcha_site_key='', **_auth_template_kw())

        user = await get_web_user_by_email(yandex_email)
        if not user:
            user = await db_one(
                "SELECT * FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1", (yandex_email,),
            )
        is_new = user is None
        if is_new:
            await create_web_user(yandex_email)
            user = await get_web_user_by_email(yandex_email)

        # Пробный период для новых пользователей
        _actual_trial_days = 0
        if is_new and _TRIAL_DAYS > 0 and user:
            try:
                async with httpx.AsyncClient(timeout=10) as _hc:
                    _tr = await _hc.post(
                        f'{_BOT_INTERNAL_URL}/api/grant-trial',
                        json={'user_id': user['telegram_id']},
                    )
                if _tr.status_code == 200:
                    _actual_trial_days = _tr.json().get('trial_days', _TRIAL_DAYS)
                    logging.info(f"[TRIAL] Yandex: пробный период выдан user={user['telegram_id']}, дней={_actual_trial_days}")
                else:
                    logging.warning(f"[TRIAL] Yandex: бот вернул {_tr.status_code}")
            except Exception as _te:
                logging.warning(f"[TRIAL] Yandex: не удалось запросить триал: {_te}")

        _show_welcome = _TRIAL_DAYS > 0 and is_new and _actual_trial_days > 0
        cabinet_url = f"/cabinet?welcome=1&trial_days={_actual_trial_days}" if _show_welcome else "/cabinet"
        response = RedirectResponse(cabinet_url, status_code=302)
        set_session(response, yandex_email, request)
        response.delete_cookie('_ystate')
        return response

    except Exception as e:
        logging.getLogger(__name__).error(f"Yandex OAuth error: {e}", exc_info=True)
        return _err("Не удалось войти через Яндекс. Попробуйте позже.")


# ── Личный кабинет ────────────────────────────────────────────────────────────

@app.get("/cabinet", response_class=HTMLResponse)
async def cabinet(request: Request):
    email = get_session_email(request)
    portal_mode = is_portal_session(email)

    # Поддержка авторизации по `?m=<token>` — нужно для перехода из
    # in-app Telegram-браузера в нативный Safari/Chrome через «Открыть в браузере».
    # Telegram передаёт текущий URL внешнему браузеру, и если у того нет cookie,
    # авторизуем его по живому magic-link токену (он не был потреблён, см.
    # auth_magic_link). После авторизации делаем чистый редирект без `?m=`,
    # чтобы убрать токен из адресной строки и истории.
    if not email:
        m_token = (request.query_params.get('m') or '').strip()
        if m_token:
            portal_info = await peek_subscription_portal_token(m_token)
            if portal_info:
                tg_id = int(portal_info['telegram_id'])
                blocked = await db_one("SELECT is_blocked FROM users WHERE telegram_id = ?", (tg_id,))
                if not (blocked and int(blocked.get('is_blocked') or 0) == 1):
                    keep_full = await redirect_if_full_session_for_portal(request, tg_id)
                    if keep_full:
                        return keep_full
                    await touch_subscription_portal_token(m_token)
                    response = RedirectResponse("/cabinet", status_code=302)
                    set_session(response, f"portal:{tg_id}", request)
                    return response

            token_info = await peek_web_auth_token(m_token)
            token_email = (token_info or {}).get('email', '').strip() if token_info else ''
            if token_email:
                # Проверяем блокировку (как в auth_magic_link)
                blocked = False
                user = await get_web_user_by_email(token_email)
                if user:
                    _chk = await db_one(
                        "SELECT is_blocked FROM users WHERE telegram_id = ?",
                        (user['telegram_id'],)
                    )
                    if _chk and int(_chk.get('is_blocked') or 0) == 1:
                        blocked = True
                if not blocked:
                    response = RedirectResponse("/cabinet", status_code=302)
                    set_session(response, token_email, request)
                    return response

    if not email:
        return RedirectResponse("/auth")

    project_name = await get_setting('project_name', 'VPN')

    # Поддержка сессии без email: tg:TELEGRAM_ID / portal:TELEGRAM_ID
    display_email = '' if portal_mode else email
    user = None
    if portal_mode:
        try:
            tg_id = int(email[7:])
            user = await db_one("SELECT * FROM users WHERE telegram_id = ?", (tg_id,))
        except Exception:
            user = None
    elif email.startswith('tg:'):
        try:
            tg_id = int(email[3:])
            user = await db_one("SELECT * FROM users WHERE telegram_id = ?", (tg_id,))
            db_email = (user or {}).get('email', '') or ''
            if db_email and not db_email.startswith('tg:'):
                display_email = db_email
            else:
                display_email = ''
        except Exception:
            user = None
    else:
        user = await get_web_user_by_email(email)
        if not user:
            user = await db_one("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email,))

    sub = None
    sub_url = None

    happ_url = None
    sub_key = None
    sub_info = {}   # детальная информация с xuiweb API

    if user:
        uid = user['telegram_id']
        sub = await db_one("SELECT * FROM users WHERE telegram_id = ?", (uid,))

        # Проверка блокировки
        if sub and int(sub.get('is_blocked') or 0) == 1:
            response = RedirectResponse("/auth/logout")
            return response

        sub_page_url  = await get_setting('sub_page_url', '')
        connect_url   = await get_setting('connect_page_url', sub_page_url)
        uuid = (user.get('xui_client_uuid') or user.get('remnawave_short_uuid') or '')

        if sub_page_url and uuid:
            sub_url = f"{sub_page_url.rstrip('/')}/sub/{uuid}"

            # Получаем детальную информацию о подписке с xuiweb /api/sub/{uuid}
            try:
                # Используем внутренний адрес xuiweb напрямую (из env, потом из настроек, потом дефолт)
                _xuiweb_base = (
                    os.getenv('XUIWEB_INTERNAL_URL', '').strip()
                    or (await get_setting('xuiweb_internal_url', '')).strip()
                    or 'REDACTED_CONFIG_VALUE'
                ).rstrip('/')
                async with httpx.AsyncClient(timeout=8, verify=False) as client:
                    api_url = f"{_xuiweb_base}/api/sub/{uuid}"
                    resp = await client.get(api_url, headers={
                        'Accept': 'text/html,application/xhtml+xml,*/*',
                        'Sec-Fetch-Dest': 'document',
                        'Sec-Fetch-Mode': 'navigate',
                    })
                    if resp.status_code == 200:
                        data = resp.json()
                        user_data = data.get('user') or {}
                        # Трафик
                        traffic_limit = int(user_data.get('trafficLimitBytes') or 0)
                        traffic_used  = int(user_data.get('trafficUsedBytes') or 0)
                        if traffic_limit > 0:
                            sub_info['traffic_limit_gb'] = round(traffic_limit / (1024**3), 2)
                            sub_info['traffic_used_gb']  = round(traffic_used  / (1024**3), 2)
                            sub_info['traffic_pct'] = min(100, round(traffic_used / traffic_limit * 100))
                        sub_info['days_left'] = user_data.get('daysLeft', '')
                        sub_info['is_active'] = user_data.get('isActive', False)
                        _expires_raw = user_data.get('expiresAt', '') or ''
                        sub_info['expires_at'] = _expires_raw[:10] if _expires_raw else ''
                        # Точный остаток по expiresAt: дни + часы (триал на сутки иначе даёт «0 дней»).
                        if _expires_raw:
                            try:
                                _exp_dt = datetime.fromisoformat(_expires_raw.replace('Z', '+00:00'))
                                if _exp_dt.tzinfo is None:
                                    _exp_dt = _exp_dt.replace(tzinfo=timezone.utc)
                                _sec = max(0, int((_exp_dt - datetime.now(timezone.utc)).total_seconds()))
                                sub_info['days_exact'] = _sec // 86400
                                sub_info['hours_rem'] = (_sec % 86400) // 3600
                                sub_info['hours_total'] = _sec // 3600
                                sub_info['mins_left'] = (_sec % 3600) // 60
                                sub_info['hours_left'] = sub_info['hours_total']
                            except Exception:
                                pass
                        # Лимит устройств — из API или из user_data
                        limit_ip_api = user_data.get('limitIp') or user_data.get('limitIp')
                        if limit_ip_api is not None:
                            sub_info['limit_ip'] = int(limit_ip_api)
            except Exception:
                pass

            # Если API не вернул limit_ip — берём из БД
            if 'limit_ip' not in sub_info and sub:
                limit_ip_db = sub.get('limit_ip') or 0
                if limit_ip_db:
                    sub_info['limit_ip'] = int(limit_ip_db)

            # Ключ подписки — URL страницы subpage
            sub_key = sub_url

    ym_acc, ym_tok, ym_sec = await _get_yoomoney_creds()
    # token (ym_tok) — необязателен: используется только для API-fallback
    # (operation-history). Quickpay и webhook верифицируются через
    # account + notification_secret.

    # Платёжные методы: единый порядок из payment_methods_order
    from payment_methods import (
        get_ordered_payment_methods,
        PAYMENT_METHOD_LABELS,
        tariff_allows_payment_methods,
        collapse_merged_tariff_methods,
    )
    _pay_conf = {}
    for _pk in (
        'payment_methods_order',
        'show_payment_yookassa', 'yookassa_shop_id', 'yookassa_secret_key',
        'show_payment_platega', 'platega_merchant_id', 'platega_api_secret',
        'show_payment_paydex', 'paydex_secret_key', 'paydex_webhook_secret',
        'show_payment_yoomoney', 'yoomoney_account', 'yoomoney_notification_secret',
        'show_payment_wata', 'REDACTED_CONFIG_VALUE',
        'show_payment_wata2', 'REDACTED_CONFIG_VALUE',
    ):
        _pay_conf[_pk] = await get_setting(_pk, '')

    site_methods = get_ordered_payment_methods('site', conf=_pay_conf)
    yookassa_on = 'yookassa' in site_methods
    platega_on = 'platega' in site_methods
    paydex_on = 'paydex' in site_methods
    yoomoney_on = 'yoomoney' in site_methods
    wata_on = 'wata' in site_methods
    wata2_on = 'wata2' in site_methods
    payment_methods_site = [{'id': m, 'label': PAYMENT_METHOD_LABELS.get(m, m)} for m in site_methods]

    # v2: метод оплаты выбирает плательщик на странице Platega → передаём пустой список
    platega_methods = []
    # Название кнопки Platega берётся из общей настройки бота (btn_payment_platega).
    # Emoji вырезаем — рядом с текстом уже отображается SVG-иконка Platega.
    platega_btn_text_raw = (await get_setting('btn_payment_platega', '🏦 Platega')) or '🏦 Platega'
    platega_btn_text = strip_emoji(platega_btn_text_raw) or 'Platega'
    # Название кнопки Wata — из той же админ-настройки бота (btn_payment_wata).
    # Emoji выкидываем — рядом уже SVG-иконка Wata.
    wata_btn_text_raw = (await get_setting('btn_payment_wata', '💳 Wata')) or '💳 Wata'
    wata_btn_text = strip_emoji(wata_btn_text_raw) or 'Wata'
    wata2_btn_text_raw = (await get_setting('btn_payment_wata2', '💳 Wata 2')) or '💳 Wata 2'
    wata2_btn_text = strip_emoji(wata2_btn_text_raw) or 'Wata 2'
    promo_on = (await get_setting('show_payment_promo_code', '1') or '1').strip() == '1'
    no_limit_plus = bool((await get_setting('remnawave_traffic_exhausted_squad_uuid', '') or '').strip())

    all_tariffs_raw = await db_get("SELECT * FROM tariffs WHERE is_active=1 ORDER BY days, COALESCE(limit_ip,0), price")

    # Фильтруем по доступным методам оплаты
    def tariff_allows(t, methods: list) -> list:
        return tariff_allows_payment_methods(t.get('payment_method'), methods)

    site_methods = get_ordered_payment_methods('site', conf=_pay_conf)

    # Объединяем тарифы с одинаковыми (days, limit_ip, price) из разных платёжных систем в один ряд
    def merge_tariffs(tariffs_list: list, methods: list) -> list:
        merged: dict = OrderedDict()
        for t in tariffs_list:
            t_methods = tariff_allows(t, methods)
            if not t_methods:
                continue
            key = (int(t.get('days') or 0), int(t.get('limit_ip') or 0), float(t.get('price') or 0))
            if key not in merged:
                t_copy = dict(t)
                t_copy['_merged_methods'] = set(t_methods)
                merged[key] = t_copy
            else:
                merged[key]['_merged_methods'].update(t_methods)
        result = []
        for t in merged.values():
            mm = t.pop('_merged_methods', set())
            t['payment_method'] = collapse_merged_tariff_methods(mm)
            t['_methods_set'] = list(mm)
            result.append(t)
        return result

    all_tariffs = merge_tariffs(all_tariffs_raw, site_methods)

    # ── Логика выбора лимита устройств ───────────────────────────────────────
    # • Новый юзер (без подписки / без лимита) — может выбрать любой лимит.
    # • Продажа расширения включена — только тарифы своего limit_ip.
    # • Продажа выключена — тарифы с лимитом не ниже текущего (ползунок).

    user_limit_ip = int((sub.get('limit_ip') or 0) if sub else 0)
    sub_end_date_str = (sub.get('REDACTED_CONFIG_VALUE_end_date') or '') if sub else ''
    has_subscription = bool(sub_end_date_str)

    all_limits = sorted(set(int(t.get('limit_ip') or 0) for t in all_tariffs))

    is_first_purchase = (not has_subscription) or (user_limit_ip <= 0)
    selling_on = await get_setting('device_upgrade_enabled', '0') == '1'
    allow_higher_limits = (not is_first_purchase) and (not selling_on)

    if is_first_purchase:
        tariffs = all_tariffs
        default_limit = min(all_limits, default=0)
    elif allow_higher_limits:
        tariffs = [
            t for t in all_tariffs
            if tariff_limit_not_below(int(t.get('limit_ip') or 0), user_limit_ip)
        ]
        allowed_limits = sort_renew_limit_pages(int(t.get('limit_ip') or 0) for t in tariffs)
        if user_limit_ip in allowed_limits:
            default_limit = user_limit_ip
        elif allowed_limits:
            default_limit = allowed_limits[0]
        else:
            default_limit = user_limit_ip
    else:
        matching = [t for t in all_tariffs if (t.get('limit_ip') or 0) == user_limit_ip]
        if not matching and all_limits:
            nearest = min(all_limits, key=lambda x: abs(x - user_limit_ip))
            matching = [t for t in all_tariffs if (t.get('limit_ip') or 0) == nearest]
        tariffs = matching
        default_limit = user_limit_ip

    return_discount_percent = 0
    if user and tariffs:
        try:
            from src.return_discount import apply_to_tariff_dicts
            rd_quote = await apply_to_tariff_dicts(int(user['telegram_id']), tariffs)
            if rd_quote and rd_quote.applied:
                return_discount_percent = rd_quote.percent
        except Exception as e:
            logging.warning(f"[WEBSITE] return_discount quote failed: {e}")

    # Группируем доступные тарифы по limit_ip для селектора в шаблоне.
    limit_groups = {}
    for t in tariffs:
        lim = int(t.get('limit_ip') or 0)
        if lim not in limit_groups:
            limit_groups[lim] = []
        limit_groups[lim].append(t)
    if allow_higher_limits:
        limit_slider_values = sort_renew_limit_pages(limit_groups.keys())
    else:
        limit_slider_values = sorted(int(x) for x in limit_groups.keys())
    show_limit_slider = (is_first_purchase or allow_higher_limits) and len(limit_groups) > 1

    # Приложения для раздела «Подключить» (website_cabinet_config → apps)
    wc_cfg = await get_website_cabinet_config()
    wc_apps = wc_cfg.get('apps') or []
    if not apps_for_cabinet(wc_apps):
        wc_apps = legacy_apps_from_settings({
            'app_link_ios': await get_setting('app_link_ios', ''),
            'app_link_ios_global': await get_setting('app_link_ios_global', ''),
            'app_link_android': await get_setting('app_link_android', ''),
            'app_link_android_apk': await get_setting('app_link_android_apk', ''),
            'app_link_windows': await get_setting('app_link_windows', ''),
            'app_link_mac': await get_setting('app_link_mac', ''),
        })
    cabinet_apps = cabinet_apps_for_template(wc_apps, STATIC_ASSET_VERSION)

    support_link = public_support_url(await get_setting('support_link', ''))

    now_str = datetime.now(timezone.utc).isoformat()

    # Реферальная программа
    ref_user_id = user['telegram_id'] if user else None
    ref_count = 0
    ref_bonus_days = 7
    ref_recent = []          # последние приглашённые (имя, дата, статус подписки)
    ref_last_date = ''       # дата последнего приглашения (MSK)
    ref_active_count = 0     # у скольких приглашённых подписка активна
    if ref_user_id:
        try:
            rows = await db_get("SELECT COUNT(*) as cnt FROM users WHERE invited_by = ?", (ref_user_id,))
            ref_count = rows[0]['cnt'] if rows else 0
        except Exception:
            pass
        try:
            ref_bonus_days = int(await get_setting('ref_bonus_on_payment_days', '7'))
        except Exception:
            ref_bonus_days = 7
        try:
            _now_utc = datetime.now(timezone.utc)
            _ref_rows = await db_get(
                "SELECT telegram_id, username, real_username, created_at, REDACTED_CONFIG_VALUE_end_date "
                "FROM users WHERE invited_by = ? "
                "ORDER BY datetime(created_at) DESC, telegram_id DESC LIMIT 10",
                (ref_user_id,),
            )
            for r in _ref_rows:
                _end = _parse_utc(r.get('REDACTED_CONFIG_VALUE_end_date'))
                if _end is None:
                    _status = 'none'
                elif _end > _now_utc:
                    _status = 'active'; ref_active_count += 1
                else:
                    _status = 'expired'
                ref_recent.append({
                    'name': _display_person_name(r.get('real_username'), r.get('username'), r.get('telegram_id')),
                    'date': format_iso_msk(r.get('created_at')),
                    'status': _status,
                })
            if _ref_rows:
                ref_last_date = format_iso_msk(_ref_rows[0].get('created_at'))
        except Exception:
            ref_recent = []

    # URL сайта: сначала из настроек БД, потом из env, потом из заголовков запроса
    site_url = (await get_setting('website_url', '')).rstrip('/')
    if not site_url:
        site_url = os.getenv('SITE_URL', '').rstrip('/')
    if not site_url:
        scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
        host = request.headers.get('x-forwarded-host', request.headers.get('host', request.url.netloc))
        site_url = f"{scheme}://{host}"
    ref_link = f"{site_url}/?ref={ref_user_id}" if ref_user_id else ''
    if (await get_setting('referral_program_enabled', '1')) != '1':
        ref_link = ''

    # Докупка трафика
    traffic_renewal_enabled = await get_setting('traffic_renewal_enabled', '0') == '1'
    traffic_topup_tariffs = []
    _is_active = sub_info.get('is_active', False) if sub_info else (
        bool(sub and sub.get('REDACTED_CONFIG_VALUE_end_date') and sub.get('REDACTED_CONFIG_VALUE_end_date', '') > now_str)
    )
    if traffic_renewal_enabled and _is_active and ref_user_id:
        try:
            if not await db_helpers.user_can_topup_traffic(ref_user_id):
                traffic_renewal_enabled = False
            else:
                _raw_traffic = await db_get(
                    "SELECT * FROM traffic_topup_tariffs WHERE is_active = 1 ORDER BY traffic_gb, price"
                )
                # Фильтруем и объединяем по (traffic_gb, price) так же как основные тарифы
                def merge_traffic_tariffs(tariffs_list: list, methods: list) -> list:
                    merged: dict = OrderedDict()
                    for t in tariffs_list:
                        t_methods = tariff_allows(t, methods)
                        if not t_methods:
                            continue
                        key = (float(t.get('traffic_gb') or 0), float(t.get('price') or 0))
                        if key not in merged:
                            t_copy = dict(t)
                            t_copy['_merged_methods'] = set(t_methods)
                            merged[key] = t_copy
                        else:
                            merged[key]['_merged_methods'].update(t_methods)
                    result = []
                    for t in merged.values():
                        mm = t.pop('_merged_methods', set())
                        t['payment_method'] = collapse_merged_tariff_methods(mm)
                        t['_methods_set'] = list(mm)
                        result.append(t)
                    return result

                traffic_topup_tariffs = merge_traffic_tariffs(_raw_traffic, site_methods)
        except Exception:
            traffic_topup_tariffs = []

    # Партнёрская программа
    partner_ref_code = (sub.get('partner_ref_code') or '') if sub else ''
    partner_balance  = float((sub.get('partner_balance_rub') or 0)) if sub else 0.0
    partner_percent  = 0
    partner_link     = ''
    partner_accruals = []
    show_partner     = False
    _show_partner_global = await get_setting('show_partner_program_button', '0') == '1'
    _partner_flag = (sub.get('show_partner_program_button') or '') if sub else ''
    # 1 — показать этому человеку, 0 — скрыть, пусто — как в настройках по умолчанию
    if _partner_flag == '1':
        show_partner = True
    elif _partner_flag == '0':
        show_partner = False
    else:
        show_partner = _show_partner_global
    # Данные загружаем только если раздел показывается и код есть
    partner_total_accrued = 0.0   # всего начислено за всё время
    partner_total_paid = 0.0      # всего выплачено (отрицательные bonus)
    partner_monthly = []          # [{label, amount}] за последние 6 календарных месяцев
    if show_partner and partner_ref_code:
        partner_link = f"{site_url}/?ref=par_{partner_ref_code}"
        try:
            partner_percent = await db_helpers.get_partner_percent(ref_user_id)
        except Exception:
            partner_percent = int(await get_setting('partner_percent_rub', '10'))
        # Начисления с именами плательщиков
        try:
            _acc_rows = await db_get(
                "SELECT pa.created_at, pa.bonus, pa.payer_id, pa.payment_id, "
                "       u.username AS payer_username, u.real_username AS payer_real_username "
                "FROM partner_accruals pa "
                "LEFT JOIN users u ON u.telegram_id = pa.payer_id "
                "WHERE pa.partner_id = ? "
                "ORDER BY datetime(pa.created_at) DESC LIMIT 10",
                (ref_user_id,),
            )
            partner_accruals = []
            for a in _acc_rows:
                _pid = (a.get('payment_id') or '').strip()
                _bonus = float(a.get('bonus') or 0)
                if _pid == 'MANUAL_ADJUST':
                    _kind = 'payout' if _bonus < 0 else 'manual'
                    _who = 'Выплата' if _bonus < 0 else 'Корректировка'
                else:
                    _kind = 'auto'
                    _who = _display_person_name(
                        a.get('payer_real_username'), a.get('payer_username'), a.get('payer_id'))
                partner_accruals.append({
                    'created_at': a.get('created_at'),
                    'bonus': _bonus,
                    'who': _who,
                    'kind': _kind,
                })
        except Exception:
            partner_accruals = []
        # Итоги: всего начислено / выплачено
        try:
            _tot = await db_one(
                "SELECT COALESCE(SUM(CASE WHEN bonus>0 THEN bonus ELSE 0 END),0) AS accrued, "
                "       COALESCE(SUM(CASE WHEN bonus<0 THEN -bonus ELSE 0 END),0) AS paid "
                "FROM partner_accruals WHERE partner_id = ?",
                (ref_user_id,),
            )
            if _tot:
                partner_total_accrued = float(_tot.get('accrued') or 0)
                partner_total_paid = float(_tot.get('paid') or 0)
        except Exception:
            pass
        # Помесячная статистика (заработано) за последние 6 календарных месяцев (MSK)
        try:
            _now_msk = datetime.now(_MOSCOW_TZ)
            _buckets = OrderedDict()
            _y, _m = _now_msk.year, _now_msk.month
            for _ in range(6):
                _buckets[(_y, _m)] = 0.0
                _m -= 1
                if _m == 0:
                    _m = 12; _y -= 1
            _oldest_y, _oldest_m = next(reversed(_buckets))
            _cutoff = _MOSCOW_TZ.localize(datetime(_oldest_y, _oldest_m, 1)).astimezone(timezone.utc)
            _pos_rows = await db_get(
                "SELECT created_at, bonus FROM partner_accruals "
                "WHERE partner_id = ? AND bonus > 0 AND datetime(created_at) >= datetime(?)",
                (ref_user_id, _cutoff.isoformat()),
            )
            for r in _pos_rows:
                _dt = _parse_utc(r.get('created_at'))
                if not _dt:
                    continue
                _msk = _dt.astimezone(_MOSCOW_TZ)
                _key = (_msk.year, _msk.month)
                if _key in _buckets:
                    _buckets[_key] += float(r.get('bonus') or 0)
            partner_monthly = [
                {'label': f"{_RU_MONTHS_SHORT[k[1]-1]} {k[0]}", 'amount': round(v, 2)}
                for k, v in _buckets.items()
            ]
        except Exception:
            partner_monthly = []

    # ── Лимит устройств: расширение и понижение ───────────────────────────────
    # Логика — в bot-процессе. Кабинет только показывает готовые варианты.
    device_upgrade = None
    device_upgrade_status = None
    device_downgrade = None
    if user and await get_setting('device_upgrade_enabled', '0') == '1':
        _uid = int(user['telegram_id'])
        _dd_on = await get_setting('device_downgrade_enabled', '1') == '1'
        try:
            async with httpx.AsyncClient(timeout=8) as _hc:
                _du_req = _hc.post(
                    f'{_BOT_INTERNAL_URL}/api/device-upgrade/options',
                    json={'user_id': _uid},
                )
                if _dd_on:
                    _du, _dd = await asyncio.gather(
                        _du_req,
                        _hc.post(
                            f'{_BOT_INTERNAL_URL}/api/device-downgrade/options',
                            json={'user_id': _uid},
                        ),
                        return_exceptions=True,
                    )
                else:
                    _du = await _du_req
                    _dd = None
            if not isinstance(_du, Exception) and getattr(_du, 'status_code', 0) == 200:
                _du_data = _du.json()
                if _du_data.get('ok'):
                    # Статус даже без вариантов — как в боте (too_few_days_left).
                    device_upgrade_status = _du_data
                    if _du_data.get('allowed') and _du_data.get('options'):
                        device_upgrade = _du_data
            elif isinstance(_du, Exception):
                logging.warning(f"[DEVICE-UPGRADE] options fetch failed: {_du}")
            if _dd is not None and not isinstance(_dd, Exception) and getattr(_dd, 'status_code', 0) == 200:
                _dd_data = _dd.json()
                if _dd_data.get('ok') and _dd_data.get('allowed') and _dd_data.get('options'):
                    device_downgrade = _dd_data
            elif isinstance(_dd, Exception):
                logging.warning(f"[DEVICE-DOWNGRADE] options fetch failed: {_dd}")
        except Exception as _due:
            logging.warning(f"[DEVICE-LIMIT] options fetch failed: {_due}")

    _welcome_trial_days = int(request.query_params.get('trial_days') or 0)
    show_welcome = request.query_params.get('welcome') == '1' and _welcome_trial_days > 0

    portal_name = ''
    portal_handle = ''
    portal_devices_used = None
    if portal_mode:
        ref_link = ''
        ref_count = 0
        ref_recent = []
        ref_last_date = ''
        ref_active_count = 0
        show_partner = False
        partner_ref_code = ''
        partner_link = ''
        partner_balance = 0.0
        partner_percent = 0
        partner_accruals = []
        partner_total_accrued = 0.0
        partner_total_paid = 0.0
        partner_monthly = []
        devices_for_template = False
        device_downgrade = None
        portal_name, portal_handle = _portal_person_label(user)
        portal_devices_used = await _count_user_devices(
            (user or {}).get('xui_client_uuid') or (user or {}).get('remnawave_short_uuid') or ''
        )
    else:
        devices_for_template = _DEVICES_ENABLED

    devices_can_delete = True
    if user and devices_for_template:
        try:
            devices_can_delete = await db_helpers.user_can_delete_own_devices(user.get('telegram_id'))
        except Exception:
            devices_can_delete = True

    return tr(request, "cabinet.html",
        project_name=project_name, email=display_email, is_authenticated=True,
        portal_mode=portal_mode,
        portal_name=portal_name if portal_mode else '',
        portal_handle=portal_handle if portal_mode else '',
        portal_devices_used=portal_devices_used if portal_mode else None,
        user=user, sub=sub, sub_url=sub_url,
        happ_url=happ_url, sub_key=sub_key,
        sub_info=sub_info,
        tariffs=tariffs,
        limit_groups=limit_groups,
        is_first_purchase=is_first_purchase,
        allow_higher_limits=allow_higher_limits,
        show_limit_slider=show_limit_slider,
        limit_slider_values=limit_slider_values,
        user_limit_ip=user_limit_ip,
        default_limit=default_limit,
        return_discount_percent=return_discount_percent,
        yookassa_on=yookassa_on,
        platega_on=platega_on,
        paydex_on=paydex_on,
        yoomoney_on=yoomoney_on,
        wata_on=wata_on,
        wata2_on=wata2_on,
        promo_on=promo_on,
        payment_methods_site=payment_methods_site,
        platega_methods=platega_methods,
        platega_btn_text=platega_btn_text,
        wata_btn_text=wata_btn_text,
        wata2_btn_text=wata2_btn_text,
        cabinet_apps=cabinet_apps,
        support_link=support_link,
        now=now_str,
        ref_link=ref_link,
        ref_count=ref_count,
        ref_bonus_days=ref_bonus_days,
        ref_recent=ref_recent,
        ref_last_date=ref_last_date,
        ref_active_count=ref_active_count,
        show_partner=show_partner,
        partner_ref_code=partner_ref_code,
        partner_link=partner_link,
        partner_balance=partner_balance,
        partner_percent=partner_percent,
        partner_accruals=partner_accruals,
        partner_total_accrued=partner_total_accrued,
        partner_total_paid=partner_total_paid,
        partner_monthly=partner_monthly,
        traffic_renewal_enabled=traffic_renewal_enabled,
        traffic_topup_tariffs=traffic_topup_tariffs,
        no_limit_plus=no_limit_plus,
        show_welcome=show_welcome,
        trial_days=_welcome_trial_days,
        devices_enabled=devices_for_template,
        devices_can_delete=devices_can_delete,
        devices_manage_lock_msg=TXT_DEVICES_MANAGE_REQUIRES_PAYMENT,
        device_upgrade=device_upgrade,
        device_upgrade_status=device_upgrade_status,
        device_downgrade=device_downgrade,
        subscription_base64=(
            base64.b64encode(sub_url.encode('utf-8')).decode('utf-8') if sub_url else ''
        ),
    )


async def _cabinet_subscription_url_for_session(session_id: str | None) -> str | None:
    """URL subpage-подписки для текущей сессии кабинета."""
    if not session_id:
        return None
    tg_id = await session_telegram_id(session_id)
    if not tg_id:
        return None
    user = await db_one(
        "SELECT xui_client_uuid, remnawave_short_uuid FROM users WHERE telegram_id = ?",
        (tg_id,),
    )
    if not user:
        return None
    uuid = (user.get('xui_client_uuid') or user.get('remnawave_short_uuid') or '').strip()
    if not uuid:
        return None
    sub_page_url = (await get_setting('sub_page_url', '')).strip()
    if not sub_page_url:
        return None
    return f"{sub_page_url.rstrip('/')}/sub/{uuid}"


async def _send_tv_to_happ(uid: str, base64_data: str) -> JSONResponse:
    uid_norm = (uid or '').strip().upper()
    if not uid_norm or len(uid_norm) != 5 or not uid_norm.isalnum():
        return JSONResponse({'ok': False, 'error': 'invalid_uid'}, status_code=400)
    if not base64_data or not isinstance(base64_data, str):
        return JSONResponse({'ok': False, 'error': 'invalid_data'}, status_code=400)
    try:
        client_kwargs = {'timeout': 10.0}
        if HAPP_TV_PROXY:
            client_kwargs['proxy'] = HAPP_TV_PROXY
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                f'https://check.happ.su/sendtv/{uid_norm}',
                json={'data': base64_data},
                headers={'Accept': 'application/json'},
            )
        body_text = (resp.text or '')[:500]
        body_json = None
        try:
            body_json = resp.json()
        except Exception:
            pass
        logging.info(f'/cabinet/sendtv/{uid_norm} → check.happ.su status={resp.status_code}')
        is_http_ok = 200 <= resp.status_code < 300
        is_body_ok = True
        if isinstance(body_json, dict):
            if body_json.get('ok') is False:
                is_body_ok = False
            elif str(body_json.get('status', '')).lower() in ('error', 'fail', 'failed'):
                is_body_ok = False
            elif body_json.get('error'):
                is_body_ok = False
        if is_http_ok and is_body_ok:
            return JSONResponse({'ok': True, 'remote': body_json})
        return JSONResponse({
            'ok': False,
            'status': resp.status_code,
            'remote': body_json,
            'error': body_text or 'remote_error',
        }, status_code=resp.status_code if not is_http_ok else 502)
    except httpx.TimeoutException:
        logging.error(f'/cabinet/sendtv/{uid_norm} failed: timeout')
        return JSONResponse({'ok': False, 'error': 'timeout'}, status_code=504)
    except Exception as e:
        logging.error(f'/cabinet/sendtv/{uid_norm} failed: {e}', exc_info=True)
        return JSONResponse({'ok': False, 'error': 'exception'}, status_code=500)


@app.post('/cabinet/sendtv/{uid}')
async def cabinet_send_tv(uid: str, request: Request):
    """Отправка подписки на Happ TV (POST из кабинета → прокси на check.happ.su)."""
    session_id = get_session_email(request)
    if not session_id:
        return JSONResponse({'ok': False, 'error': 'unauthorized'}, status_code=401)

    sub_url = await _cabinet_subscription_url_for_session(session_id)
    if not sub_url:
        return JSONResponse({'ok': False, 'error': 'no_REDACTED_CONFIG_VALUE'}, status_code=400)

    base64_data = base64.b64encode(sub_url.encode('utf-8')).decode('utf-8')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    client_data = (payload or {}).get('data')
    if client_data and isinstance(client_data, str) and client_data.strip():
        if client_data.strip() != base64_data:
            logging.warning('[sendtv] client data mismatch — using server REDACTED_CONFIG_VALUE URL')
    return await _send_tv_to_happ(uid, base64_data)


# ── Rate limiter для платежей ─────────────────────────────────────────────────
# In-memory: ключ → список timestamp-ов попыток
# Не требует БД, чистится автоматически при каждом обращении
_payment_attempts: dict = defaultdict(list)
_PAYMENT_LIMIT  = int(os.getenv('PAYMENT_RATE_LIMIT', '3'))    # максимум попыток
_PAYMENT_WINDOW = int(os.getenv('PAYMENT_RATE_WINDOW', '300'))  # окно в секундах (5 минут)

def _payment_rate_limit(uid: int) -> tuple[bool, int]:
    """
    Проверяет лимит платёжных запросов для пользователя.
    Возвращает (разрешено, секунд_до_сброса).
    Записывает попытку только если разрешено.
    """
    now = time.time()
    attempts = _payment_attempts[uid]
    # Удаляем устаревшие записи за пределами окна
    attempts[:] = [t for t in attempts if now - t < _PAYMENT_WINDOW]
    if len(attempts) >= _PAYMENT_LIMIT:
        retry_after = int(_PAYMENT_WINDOW - (now - attempts[0])) + 1
        return False, retry_after
    attempts.append(now)
    return True, 0


# ── Оплата ────────────────────────────────────────────────────────────────────

@app.post("/pay/traffic/{tariff_id}")
async def pay_traffic(request: Request, tariff_id: int):
    """Оплата докупки трафика."""
    email = get_session_email(request)
    if not email:
        return JSONResponse({'ok': False, 'error': 'Необходима авторизация'}, status_code=401)

    tariff = await db_one(
        "SELECT * FROM traffic_topup_tariffs WHERE id = ? AND is_active = 1", (tariff_id,)
    )
    if not tariff:
        return JSONResponse({'ok': False, 'error': 'Тариф не найден'}, status_code=404)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({'ok': False, 'error': 'Пользователь не найден'}, status_code=404)

    uid = user['telegram_id']
    if int(user.get('is_blocked') or 0) == 1:
        return JSONResponse({'ok': False, 'error': 'Аккаунт заблокирован'}, status_code=403)

    if (await get_setting('traffic_renewal_enabled', '0')) != '1':
        return JSONResponse({'ok': False, 'error': 'Докупка трафика недоступна'}, status_code=403)
    if not await db_helpers.user_can_topup_traffic(uid):
        return JSONResponse({'ok': False, 'error': 'Докупка трафика недоступна'}, status_code=403)

    # Берём валидный email из записи пользователя (сессия может быть tg:ID)
    user_email = (user.get('email') or '').strip()
    if not user_email or '@' not in user_email or user_email.startswith('tg:'):
        user_email = ''

    allowed, retry_after = _payment_rate_limit(uid)
    if not allowed:
        logging.warning(f"[PAY-LIMIT] traffic uid={uid} превышен лимит, retry={retry_after}s")
        return JSONResponse(
            {'ok': False, 'error': 'Превышен лимит запросов. Попробуйте позже.'},
            status_code=429,
        )

    amount = float(tariff['price'])
    traffic_gb = int(tariff.get('traffic_gb') or 0)

    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host = request.headers.get('host', request.url.netloc)
    return_url = f"{scheme}://{host}/cabinet?paid=1"

    form = await request.form()
    method = form.get('method', 'yookassa')

    # Метаданные с payment_type=traffic_renewal — main.py их обработает
    # tariff_id не передаём — create_*_payment_shared берёт его из tariff['id'] сам
    extra_meta = {
        "payment_type": "traffic_renewal",
        "traffic_to_add_gb": traffic_gb,
    }

    result = None
    if method == 'yookassa':
        shop_id, secret = await _get_yookassa_creds()
        if not shop_id or not secret:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        fake_tariff = {
            'id': tariff_id, 'days': 0, 'price': amount,
            'limit_ip': 0, 'currency': 'RUB', 'name': tariff.get('name', ''),
        }
        result = await create_yookassa_payment_shared(
            shop_id=shop_id, secret_key=secret,
            amount=amount, currency='RUB',
            tariff=fake_tariff, user_id=uid, return_url=return_url,
            registration_type='site', email=user_email,
            **extra_meta,
        )
    elif method == 'platega':
        merchant_id, api_secret = await _get_platega_creds()
        if not merchant_id or not api_secret:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        fake_tariff = {
            'id': tariff_id, 'days': 0, 'price': amount,
            'limit_ip': 0, 'currency': 'RUB', 'name': tariff.get('name', ''),
        }
        result = await create_platega_payment_shared(
            merchant_id=merchant_id, api_secret=api_secret,
            amount=amount, tariff=fake_tariff, user_id=uid, return_url=return_url,
            registration_type='site', email=user_email,
            **extra_meta,
        )
    elif method == 'paydex':
        secret_key = (await get_setting('paydex_secret_key', '') or '').strip()
        if not secret_key:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        fake_tariff = {
            'id': tariff_id, 'days': 0, 'price': amount,
            'limit_ip': 0, 'currency': 'RUB', 'name': tariff.get('name', ''),
        }
        result = await create_paydex_payment_shared(
            secret_key,
            amount=amount, tariff=fake_tariff, user_id=uid, return_url=return_url,
            registration_type='site', email=user_email,
            **extra_meta,
        )
    elif method == 'yoomoney':
        account, ym_token, ym_notif = await _get_yoomoney_creds()
        # ym_token не обязателен (см. _get_yoomoney_creds): для создания платежа
        # и приёма webhook'а достаточно account + notification_secret.
        if not account or not ym_notif:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        ym_payment_id = f"YOOMONEY_TRAFFIC_RENEWAL_{int(time.time())}_{uid}"
        ym_meta = {
            "payment_type": "traffic_renewal",
            "telegram_user_id": uid,
            "user_id": uid,            # дублируем для совместимости с YooMoney-веткой webhook'а
            "price": amount,
            "amount": amount,          # webhook читает meta['amount']
            "currency": "RUB",
            "traffic_to_add_gb": traffic_gb,
            "tariff_id": tariff_id,
            "registration_type": "site",
            "payment_method": "YooMoney",
        }
        url = await create_yoomoney_quickpay(
            account=account,
            telegram_id=uid,
            payment_id=ym_payment_id,
            amount=amount,
            currency='RUB',
            target_text=f"Продление трафика (+{traffic_gb} GB)",
            metadata=ym_meta,
        )
        result = (ym_payment_id, url) if url else None
    elif method in ('wata', 'wata2'):
        wata_token, wata_pid = await _get_wata_creds(method)
        if not wata_token:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        result = await create_wata_payment_traffic_renewal(
            wata_token,
            user_id=uid,
            price=amount,
            traffic_to_add_gb=traffic_gb,
            return_url=return_url,
            currency='RUB',
            tariff_id=tariff_id,
            terminal_public_id=wata_pid,
            registration_type='site',
            email=user_email,
            channel=method,
        )
    else:
        return JSONResponse({'ok': False, 'error': 'Неизвестный метод оплаты'}, status_code=400)

    url = result[1] if result else None
    if not url:
        return JSONResponse({'ok': False, 'error': 'Ошибка создания платежа'}, status_code=500)

    return JSONResponse({'ok': True, 'redirect': url})


@app.post("/pay/promo-code")
async def pay_promo_code(request: Request):
    """Активация промокода (как «Оплатить кодом» в Telegram-боте)."""
    email = get_session_email(request)
    if not email:
        return JSONResponse({'ok': False, 'error': 'Необходима авторизация'}, status_code=401)

    if (await get_setting('show_payment_promo_code', '1') or '1').strip() != '1':
        return JSONResponse({'ok': False, 'error': 'Оплата кодом временно недоступна.'}, status_code=403)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({'ok': False, 'error': 'Пользователь не найден'}, status_code=404)

    uid = int(user['telegram_id'])
    if int(user.get('is_blocked') or 0) == 1:
        return JSONResponse({'ok': False, 'error': 'Аккаунт заблокирован'}, status_code=403)

    form = await request.form()
    code = (form.get('code') or '').strip().upper()
    if not code:
        return JSONResponse({'ok': False, 'error': 'Введите промокод'}, status_code=400)

    allowed, retry_after = _payment_rate_limit(uid)
    if not allowed:
        logging.warning(f"[PAY-LIMIT] promo-code uid={uid} превышен лимит, retry={retry_after}s")
        return JSONResponse(
            {'ok': False, 'error': 'Превышен лимит запросов. Попробуйте позже.'},
            status_code=429,
        )

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f'{_BOT_INTERNAL_URL}/api/redeem-promo-code',
                json={'user_id': uid, 'code': code},
            )
        data = resp.json() if resp.content else {}
    except Exception as e:
        logging.error(f"[PROMO-CODE] bot API uid={uid}: {e}", exc_info=True)
        return JSONResponse(
            {'ok': False, 'error': 'Сервис временно недоступен. Попробуйте позже.'},
            status_code=503,
        )

    if not data.get('ok'):
        err = _strip_html(data.get('error_message') or data.get('error') or 'Не удалось применить код.')
        status = resp.status_code if resp.status_code >= 400 else 400
        return JSONResponse({'ok': False, 'error': err}, status_code=status)

    message = _strip_html(data.get('message') or 'Код применён')
    logging.info(f"[PROMO-CODE] uid={uid} code={code} ok")
    return JSONResponse({
        'ok': True,
        'message': message,
        'days': data.get('days'),
        'expiry_date': data.get('expiry_date'),
    })


@app.post("/pay/device-upgrade")
async def pay_device_upgrade(request: Request):
    """Расширение лимита устройств. uid берётся из подписанной сессии,
    new_limit валидируется ботом (защита от понижения лимита)."""
    email = get_session_email(request)
    if not email:
        return JSONResponse({'ok': False, 'error': 'Необходима авторизация'}, status_code=401)
    if await get_setting('device_upgrade_enabled', '0') != '1':
        return JSONResponse({'ok': False, 'error': 'Функция недоступна'}, status_code=403)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({'ok': False, 'error': 'Пользователь не найден'}, status_code=404)
    uid = user['telegram_id']
    if int(user.get('is_blocked') or 0) == 1:
        return JSONResponse({'ok': False, 'error': 'Аккаунт заблокирован'}, status_code=403)

    form = await request.form()
    method = (form.get('method') or 'yookassa').strip().lower()
    if method not in ('yookassa', 'platega', 'paydex', 'yoomoney', 'wata', 'wata2'):
        return JSONResponse({'ok': False, 'error': 'Неизвестный метод оплаты'}, status_code=400)
    try:
        new_limit = int(form.get('new_limit') or 0)
    except (ValueError, TypeError):
        new_limit = 0
    if new_limit <= 0:
        return JSONResponse({'ok': False, 'error': 'Неверный лимит'}, status_code=400)

    allowed, retry_after = _payment_rate_limit(uid)
    if not allowed:
        logging.warning(f"[PAY-LIMIT] device-upgrade uid={uid} превышен лимит, retry={retry_after}s")
        return JSONResponse(
            {'ok': False, 'error': 'Превышен лимит запросов. Попробуйте позже.'},
            status_code=429,
        )

    user_email = (user.get('email') or '').strip()
    if not user_email or '@' not in user_email or user_email.startswith('tg:'):
        user_email = ''

    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host = request.headers.get('host', request.url.netloc)
    return_url = f"{scheme}://{host}/cabinet?paid=1"

    try:
        async with httpx.AsyncClient(timeout=15) as hc:
            r = await hc.post(
                f'{_BOT_INTERNAL_URL}/api/device-upgrade/create-payment',
                json={
                    'user_id': int(uid),
                    'new_limit': new_limit,
                    'method': method,
                    'return_url': return_url,
                    'email': user_email,
                },
            )
        data = r.json()
    except Exception as e:
        logging.error(f"[DEVICE-UPGRADE] create-payment failed: {e}")
        return JSONResponse({'ok': False, 'error': 'Сервис временно недоступен'}, status_code=502)

    if r.status_code == 200 and data.get('ok') and data.get('redirect'):
        return JSONResponse({'ok': True, 'redirect': data['redirect']})

    reason_texts = {
        'feature_disabled': 'Расширение лимита временно недоступно.',
        'no_active_REDACTED_CONFIG_VALUE': 'Нет активной подписки.',
        'too_few_days_left': 'Слишком мало дней до конца подписки.',
        'over_max_limit': 'Превышен максимальный лимит.',
        'already_unlimited': 'У вас уже безлимит по устройствам.',
        'not_an_upgrade': 'Новый лимит должен быть больше текущего.',
        'no_options': 'Нет доступных вариантов.',
    }
    err = reason_texts.get(data.get('reason')) or data.get('error') or 'Не удалось создать платёж'
    return JSONResponse(
        {'ok': False, 'error': err},
        status_code=(r.status_code if r.status_code >= 400 else 400),
    )


@app.post("/api/device-downgrade")
async def cabinet_device_downgrade(request: Request):
    """Бесплатное понижение лимита. uid из сессии, new_limit валидирует бот."""
    email = get_session_email(request)
    if not email:
        return JSONResponse({'ok': False, 'error': 'Необходима авторизация'}, status_code=401)
    if await get_setting('device_upgrade_enabled', '0') != '1':
        return JSONResponse({'ok': False, 'error': 'Функция недоступна'}, status_code=403)
    if await get_setting('device_downgrade_enabled', '1') != '1':
        return JSONResponse({'ok': False, 'error': 'Уменьшение лимита отключено'}, status_code=403)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({'ok': False, 'error': 'Пользователь не найден'}, status_code=404)
    uid = user['telegram_id']
    if int(user.get('is_blocked') or 0) == 1:
        return JSONResponse({'ok': False, 'error': 'Аккаунт заблокирован'}, status_code=403)

    form = await request.form()
    try:
        new_limit = int(form.get('new_limit') or 0)
    except (ValueError, TypeError):
        new_limit = 0
    if new_limit <= 0:
        return JSONResponse({'ok': False, 'error': 'Неверный лимит'}, status_code=400)

    try:
        async with httpx.AsyncClient(timeout=15) as hc:
            r = await hc.post(
                f'{_BOT_INTERNAL_URL}/api/device-downgrade/apply',
                json={'user_id': int(uid), 'new_limit': new_limit},
            )
        data = r.json()
    except Exception as e:
        logging.error(f"[DEVICE-DOWNGRADE] apply failed: {e}")
        return JSONResponse({'ok': False, 'error': 'Сервис временно недоступен'}, status_code=502)

    if r.status_code == 200 and data.get('ok') and data.get('applied'):
        logging.info(
            f"[DEVICE-DOWNGRADE] uid={uid} {data.get('old_limit')}->{data.get('new_limit')}"
        )
        return JSONResponse({
            'ok': True,
            'applied': True,
            'old_limit': data.get('old_limit'),
            'new_limit': data.get('new_limit'),
            'occupied': data.get('occupied'),
        })

    reason_texts = {
        'at_min_limit': 'Лимит уже на минимуме — ниже понизить нельзя.',
        'already_unlimited': 'У вас безлимит по устройствам — понижать нечего.',
        'invalid_new_limit': 'Некорректное значение лимита.',
        'user_not_found': 'Профиль не найден.',
        'devices_busy': 'Сначала удалите лишние устройства.',
        'apply_failed': 'Не удалось изменить лимит. Попробуйте позже.',
        'feature_disabled': 'Уменьшение лимита устройств отключено.',
    }
    reason = data.get('reason')
    err = reason_texts.get(reason) or data.get('error') or 'Не удалось уменьшить лимит'
    return JSONResponse(
        {
            'ok': False,
            'error': err,
            'reason': reason,
            'occupied': data.get('occupied'),
            'old_limit': data.get('old_limit'),
            'new_limit': data.get('new_limit'),
        },
        status_code=(r.status_code if r.status_code >= 400 else 400),
    )


@app.post("/pay/{tariff_id}")
async def pay(request: Request, tariff_id: int):
    email = get_session_email(request)
    if not email:
        return JSONResponse({'ok': False, 'error': 'Необходима авторизация'}, status_code=401)

    form = await request.form()
    method = form.get('method', 'yookassa')

    tariff = await db_one("SELECT * FROM tariffs WHERE id = ? AND is_active = 1", (tariff_id,))
    if not tariff:
        return JSONResponse({'ok': False, 'error': 'Тариф не найден'}, status_code=404)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({'ok': False, 'error': 'Пользователь не найден'}, status_code=404)

    uid = user['telegram_id']

    # Берём валидный email из записи пользователя (сессия может быть tg:ID)
    user_email = (user.get('email') or '').strip()
    if not user_email or '@' not in user_email or user_email.startswith('tg:'):
        user_email = ''

    # ── Защита от подмены tariff_id ──────────────────────────────────────────
    # Логика синхронна с рендером тарифов в /cabinet:
    #   • Первая покупка → любой лимит.
    #   • Продажа расширения включена → только текущий limit_ip.
    #   • Продажа выключена → лимит не ниже текущего.
    db_user = user
    if int(db_user.get('is_blocked') or 0) == 1:
        return JSONResponse({'ok': False, 'error': 'Аккаунт заблокирован'}, status_code=403)
    if db_user:
        existing_limit = int(db_user.get('limit_ip') or 0)
        sub_end_str = (db_user.get('REDACTED_CONFIG_VALUE_end_date') or '').strip()
        has_sub = bool(sub_end_str)
        tariff_limit = int(tariff.get('limit_ip') or 0)

        is_first_purchase = (not has_sub) or (existing_limit <= 0)
        selling_on = await get_setting('device_upgrade_enabled', '0') == '1'
        if is_first_purchase:
            allowed = True
        elif not selling_on:
            allowed = tariff_limit_not_below(tariff_limit, existing_limit)
        else:
            allowed = tariff_limit == existing_limit

        if not allowed:
            logging.warning(
                f"[WEBSITE] Попытка купить недопустимый тариф: user={uid}, "
                f"existing_limit={existing_limit}, tariff_limit={tariff_limit}"
            )
            err_text = (
                'Можно продлить тариф с лимитом не ниже вашего текущего.'
                if not selling_on else
                'Можно продлить только тариф с вашим текущим лимитом устройств.'
            )
            return JSONResponse({'ok': False, 'error': err_text}, status_code=403)
    # ─────────────────────────────────────────────────────────────────────────

    allowed, retry_after = _payment_rate_limit(uid)
    if not allowed:
        logging.warning(f"[PAY-LIMIT] sub uid={uid} превышен лимит, retry={retry_after}s")
        return JSONResponse(
            {'ok': False, 'error': 'Превышен лимит запросов. Попробуйте позже.'},
            status_code=429,
        )

    if method not in ('yookassa', 'platega', 'paydex', 'yoomoney', 'wata', 'wata2'):
        return JSONResponse({'ok': False, 'error': 'Неизвестный метод оплаты'}, status_code=400)

    from src.return_discount import consume_for_payment
    original_amount = float(tariff['price'])
    quoted = await consume_for_payment(
        uid,
        original_amount,
        f"WEB_{uid}_{tariff_id}_{secrets.token_hex(8)}",
    )
    amount = quoted.amount
    rd_extra = quoted.meta_extra()

    scheme = request.headers.get('x-forwarded-proto', request.url.scheme)
    host = request.headers.get('host', request.url.netloc)
    return_url = f"{scheme}://{host}/cabinet?paid=1"

    result = None
    if method == 'yookassa':
        shop_id, secret = await _get_yookassa_creds()
        if not shop_id or not secret:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        result = await create_yookassa_payment_shared(
            shop_id=shop_id, secret_key=secret,
            amount=amount, currency=tariff.get('currency', 'RUB'),
            tariff=tariff, user_id=uid, return_url=return_url,
            registration_type='site', email=user_email,
            **rd_extra,
        )
    elif method == 'platega':
        merchant_id, api_secret = await _get_platega_creds()
        if not merchant_id or not api_secret:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        result = await create_platega_payment_shared(
            merchant_id=merchant_id, api_secret=api_secret,
            amount=amount, tariff=tariff, user_id=uid, return_url=return_url,
            registration_type='site', email=user_email,
            **rd_extra,
        )
    elif method == 'paydex':
        secret_key = (await get_setting('paydex_secret_key', '') or '').strip()
        if not secret_key:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        result = await create_paydex_payment_shared(
            secret_key,
            amount=amount, tariff=tariff, user_id=uid, return_url=return_url,
            registration_type='site', email=user_email,
            **rd_extra,
        )
    elif method == 'yoomoney':
        account, ym_token, ym_notif = await _get_yoomoney_creds()
        # ym_token не обязателен (см. _get_yoomoney_creds).
        if not account or not ym_notif:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        ym_payment_id = f"YOOMONEY_{int(time.time())}_{uid}_{tariff_id}"
        ym_meta = {
            "telegram_user_id": uid,
            "user_id": uid,                       # webhook читает meta['user_id']
            "REDACTED_CONFIG_VALUE_days": int(tariff.get('days') or 0),
            "days": int(tariff.get('days') or 0),
            "limit_ip": int(tariff.get('limit_ip') or 0),
            "price": amount,
            "amount": amount,                     # webhook читает meta['amount']
            "currency": tariff.get('currency', 'RUB'),
            "tariff_id": tariff_id,
            "registration_type": "site",
            "payment_method": "YooMoney",
        }
        ym_meta.update(rd_extra)
        url = await create_yoomoney_quickpay(
            account=account,
            telegram_id=uid,
            payment_id=ym_payment_id,
            amount=amount,
            currency=tariff.get('currency', 'RUB'),
            target_text=f"Подписка {tariff.get('name', '')}".strip(),
            metadata=ym_meta,
        )
        result = (ym_payment_id, url) if url else None
    elif method in ('wata', 'wata2'):
        wata_token, wata_pid = await _get_wata_creds(method)
        if not wata_token:
            return JSONResponse({'ok': False, 'error': 'Оплата временно недоступна.'}, status_code=503)
        result = await create_wata_payment_shared(
            wata_token,
            amount=amount,
            tariff=tariff,
            user_id=uid,
            return_url=return_url,
            registration_type='site',
            email=user_email,
            currency=tariff.get('currency', 'RUB'),
            terminal_public_id=wata_pid,
            channel=method,
            **rd_extra,
        )
    else:
        return JSONResponse({'ok': False, 'error': 'Неизвестный метод оплаты'}, status_code=400)

    url = result[1] if result else None
    if not url:
        return JSONResponse({'ok': False, 'error': 'Ошибка оплаты. Попробуйте позже.'}, status_code=500)

    return JSONResponse({'ok': True, 'redirect': url})


# -- Мои устройства -----------------------------------------------------------
@app.delete("/api/my-devices/{hwid}")
async def api_delete_device(hwid: str, request: Request):
    """Удаляет устройство пользователя по HWID. UUID берётся из сессии — пользователь может удалять только свои устройства."""
    if not _DEVICES_ENABLED:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    email = get_session_email(request)
    if not email:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    if not hwid or len(hwid) < 4 or len(hwid) > 128:
        return JSONResponse({"ok": False, "error": "Invalid hwid"}, status_code=400)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({"ok": False, "error": "User not found"}, status_code=404)

    uuid = (user.get("xui_client_uuid") or user.get("remnawave_short_uuid") or "").strip()
    if not uuid:
        return JSONResponse({"ok": False, "error": "No REDACTED_CONFIG_VALUE"}, status_code=400)

    if not await db_helpers.user_can_delete_own_devices(user.get("telegram_id")):
        return JSONResponse(
            {"ok": False, "error": TXT_DEVICES_MANAGE_REQUIRES_PAYMENT},
            status_code=403,
        )

    try:
        _xuiweb_base = (
            os.getenv("XUIWEB_INTERNAL_URL", "").strip()
            or (await get_setting("xuiweb_internal_url", "")).strip()
            or "REDACTED_CONFIG_VALUE"
        ).rstrip("/")
        async with httpx.AsyncClient(timeout=6, verify=False) as client:
            resp = await client.delete(f"{_xuiweb_base}/devices/{uuid}/{hwid}")
        if resp.status_code == 200:
            return JSONResponse({"ok": True})
        if resp.status_code == 404:
            return JSONResponse({"ok": False, "error": "Device not found"}, status_code=404)
        return JSONResponse({"ok": False, "error": f"xuiweb {resp.status_code}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


async def _trash_ctx(request: Request):
    """(uuid, base, error_response) для эндпоинтов корзины — только свой uuid из сессии."""
    if not _DEVICES_ENABLED:
        return None, None, JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    email = get_session_email(request)
    if not email:
        return None, None, JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    user = await get_user_from_session(email)
    if not user:
        return None, None, JSONResponse({"ok": False, "error": "User not found"}, status_code=404)
    uuid = (user.get("xui_client_uuid") or user.get("remnawave_short_uuid") or "").strip()
    if not uuid:
        return None, None, JSONResponse({"ok": True, "devices": [], "count": 0})
    base = (
        os.getenv("XUIWEB_INTERNAL_URL", "").strip()
        or (await get_setting("xuiweb_internal_url", "")).strip()
        or "REDACTED_CONFIG_VALUE"
    ).rstrip("/")
    return uuid, base, None


@app.get("/api/my-devices-trash")
async def api_my_devices_trash(request: Request):
    """Корзина устройств клиента."""
    uuid, base, err = await _trash_ctx(request)
    if err:
        return err
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            resp = await client.get(f"{base}/devices/{uuid}/trash")
        if resp.status_code == 200:
            items = [
                {k: v for k, v in d.items() if k not in ('ip_address', 'uuid')}
                for d in resp.json().get("devices", [])
            ]
            return JSONResponse({"ok": True, "devices": items, "count": len(items)})
        return JSONResponse({"ok": False, "error": f"xuiweb {resp.status_code}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/my-devices-trash/{hwid}/restore")
async def api_my_devices_trash_restore(hwid: str, request: Request):
    """Восстановить одно устройство из корзины."""
    if not hwid or len(hwid) < 4 or len(hwid) > 128:
        return JSONResponse({"ok": False, "error": "Invalid hwid"}, status_code=400)
    uuid, base, err = await _trash_ctx(request)
    if err:
        return err
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            resp = await client.delete(f"{base}/devices/{uuid}/trash/{hwid}")
        if resp.status_code == 200:
            return JSONResponse({"ok": True})
        if resp.status_code == 404:
            return JSONResponse({"ok": False, "error": "Устройства нет в корзине"}, status_code=404)
        return JSONResponse({"ok": False, "error": f"xuiweb {resp.status_code}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.delete("/api/my-devices-trash")
async def api_my_devices_trash_clear(request: Request):
    """Очистить корзину устройств целиком."""
    uuid, base, err = await _trash_ctx(request)
    if err:
        return err
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            resp = await client.delete(f"{base}/devices/{uuid}/trash")
        if resp.status_code == 200:
            return JSONResponse({"ok": True, "removed": resp.json().get("removed", 0)})
        return JSONResponse({"ok": False, "error": f"xuiweb {resp.status_code}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/my-devices/{hwid}/name")
async def api_rename_device(hwid: str, request: Request):
    """Задаёт пользовательское имя устройству. UUID берётся из сессии — только свои устройства."""
    if not _DEVICES_ENABLED:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    email = get_session_email(request)
    if not email:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    if not hwid or len(hwid) < 4 or len(hwid) > 128:
        return JSONResponse({"ok": False, "error": "Invalid hwid"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        body = {}
    custom_name = (body or {}).get("custom_name", "") if isinstance(body, dict) else ""

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({"ok": False, "error": "User not found"}, status_code=404)

    uuid = (user.get("xui_client_uuid") or user.get("remnawave_short_uuid") or "").strip()
    if not uuid:
        return JSONResponse({"ok": False, "error": "No REDACTED_CONFIG_VALUE"}, status_code=400)

    try:
        _xuiweb_base = (
            os.getenv("XUIWEB_INTERNAL_URL", "").strip()
            or (await get_setting("xuiweb_internal_url", "")).strip()
            or "REDACTED_CONFIG_VALUE"
        ).rstrip("/")
        async with httpx.AsyncClient(timeout=6, verify=False) as client:
            resp = await client.post(
                f"{_xuiweb_base}/devices/{uuid}/{hwid}/name",
                json={"custom_name": custom_name},
            )
        if resp.status_code == 200:
            data = resp.json()
            return JSONResponse({"ok": True, "custom_name": data.get("custom_name", "")})
        if resp.status_code == 404:
            return JSONResponse({"ok": False, "error": "Device not found"}, status_code=404)
        return JSONResponse({"ok": False, "error": f"xuiweb {resp.status_code}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/my-devices")
async def api_my_devices(request: Request):
    """Проксирует запрос к xuiweb /devices/{uuid} (доступно только локально)."""
    if not _DEVICES_ENABLED:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    email = get_session_email(request)
    if not email:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    user = await get_user_from_session(email)
    if not user:
        return JSONResponse({"ok": False, "error": "User not found"}, status_code=404)

    uuid = (user.get("xui_client_uuid") or user.get("remnawave_short_uuid") or "").strip()
    can_delete = await db_helpers.user_can_delete_own_devices(user.get("telegram_id"))
    if not uuid:
        return JSONResponse({
            "ok": True,
            "devices": [],
            "count": 0,
            "can_delete_devices": can_delete,
        })

    try:
        _xuiweb_base = (
            os.getenv("XUIWEB_INTERNAL_URL", "").strip()
            or (await get_setting("xuiweb_internal_url", "")).strip()
            or "REDACTED_CONFIG_VALUE"
        ).rstrip("/")
        async with httpx.AsyncClient(timeout=6, verify=False) as client:
            resp = await client.get(f"{_xuiweb_base}/devices/{uuid}")
        if resp.status_code == 200:
            data = resp.json()
            # Убираем ip_address — пользователю не нужен, не выводится на фронте
            devices = [
                {k: v for k, v in d.items() if k != 'ip_address'}
                for d in data.get("devices", [])
            ]
            return JSONResponse({
                "ok": True,
                "devices": devices,
                "count": data.get("count", 0),
                "can_delete_devices": can_delete,
            })
        return JSONResponse({"ok": False, "error": f"xuiweb {resp.status_code}"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
