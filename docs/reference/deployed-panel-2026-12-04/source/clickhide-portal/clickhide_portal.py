"""Independent, REDACTED_CONFIG_VALUE-scoped adapter for the existing website. No subpage patches."""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse

PREFIX = '/api/clickhide/v1'
METHODS = {'yookassa', 'platega', 'yoomoney', 'wata', 'wata2'}
REQUIRED = ('cabinet', 'api_my_devices', 'pay', 'pay_device_upgrade',
            'cabinet_device_downgrade', 'get_user_from_session', 'get_setting',
            'set_session', 'peek_REDACTED_CONFIG_VALUE_portal_token', 'peek_web_auth_token')


class CheckoutTickets:
    """Private persisted redirects: the ClickHide link itself expires after ten minutes."""
    TTL = 600

    def __init__(self, path=None):
        self.path = str(path or Path(__file__).with_name('checkout-links.sqlite3'))
        self.db = None

    def connection(self):
        if self.db is None:
            if self.path != ':memory:':
                descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(descriptor)
                os.chmod(self.path, 0o600)
            self.db = sqlite3.connect(self.path, timeout=5)
            self.db.execute('CREATE TABLE IF NOT EXISTS checkout_links (key TEXT PRIMARY KEY, target TEXT NOT NULL, expires INTEGER NOT NULL)')
        return self.db

    def issue(self, target, now):
        db = self.connection()
        with db:
            db.execute('DELETE FROM checkout_links WHERE expires <= ?', (now,))
            if db.execute('SELECT COUNT(*) FROM checkout_links').fetchone()[0] >= 4096:
                raise HTTPException(429, 'Сервис занят. Повторите позже.')
            ticket = secrets.token_urlsafe(32)
            db.execute('INSERT INTO checkout_links VALUES (?,?,?)',
                       (hashlib.sha256(ticket.encode()).hexdigest(), target, now + self.TTL))
        return ticket, now + self.TTL

    def resolve(self, ticket, now):
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket):
            return None
        db = self.connection()
        row = db.execute('SELECT target,expires FROM checkout_links WHERE key=?',
                         (hashlib.sha256(ticket.encode()).hexdigest(),)).fetchone()
        with db:
            db.execute('DELETE FROM checkout_links WHERE expires <= ?', (now,))
        return row[0] if row and row[1] > now else None

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None


def clean(value, limit=160):
    return ''.join(c for c in str(value or '') if ord(c) >= 32)[:limit].strip()


def money(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
        return format(amount.quantize(Decimal('0.01')), 'f')
    except (InvalidOperation, ValueError):
        raise HTTPException(502, 'Не удалось получить актуальную стоимость')


def epoch(value):
    try:
        date = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return max(0, int(date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp()))
    except (ValueError, TypeError):
        return 0


def load_website():
    path = Path(os.environ.get('CLICKHIDE_WEBSITE_PATH', 'REDACTED_CONFIG_VALUE')).resolve()
    for folder in (path.parent.parent, path.parent):
        sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location('clickhide_vendor_website', path)
    if not spec or not spec.loader:
        raise RuntimeError('Website module unavailable')
    site = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = site
    spec.loader.exec_module(site)
    if os.environ.get("CLICKHIDE_DEVICES_ENABLED") == "1" and hasattr(site, "_DEVICES_ENABLED"):
        site._DEVICES_ENABLED = True
    return site


class Adapter:
    def __init__(self, site=None, public_origin=None, checkout_path=None):
        self.site = site
        self.public = (public_origin or os.environ.get('CLICKHIDE_PUBLIC_ORIGIN', 'REDACTED_CONFIG_VALUE')).rstrip('/')
        parsed = urlsplit(self.public)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise ValueError('CLICKHIDE_PUBLIC_ORIGIN must be an HTTPS origin')
        self.rates = OrderedDict()
        self.operations = OrderedDict()
        self.tickets = CheckoutTickets(checkout_path)
        self.fallback_device_key = secrets.token_bytes(32)

    def website(self):
        if self.site is None:
            self.site = load_website()
        if any(not callable(getattr(self.site, name, None)) for name in REQUIRED):
            raise HTTPException(503, 'Интеграция временно недоступна после обновления сайта')
        return self.site

    async def body(self, request):
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > 8192:
                raise HTTPException(413, 'Слишком большой запрос')
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            raise HTTPException(400, 'Неверный запрос')
        if not isinstance(data, dict):
            raise HTTPException(400, 'Неверный запрос')
        return data

    async def auth(self, request, data):
        site = self.website()
        authorization = request.headers.get('authorization', '')
        if not re.fullmatch(r'Bearer [A-Za-z0-9_+=/.-]{16,512}', authorization):
            raise HTTPException(401, 'Откройте подписку заново, чтобы обновить доступ к кабинету')
        token = authorization[7:]
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        previous, count = self.rates.get(key, (now, 0))
        if now - previous >= 60:
            previous, count = now, 0
        self.rates[key] = previous, count + 1
        self.rates.move_to_end(key)
        while len(self.rates) > 2048:
            self.rates.popitem(last=False)
        if count >= 30:
            raise HTTPException(429, 'Слишком много запросов. Подождите минуту.')
        identity = str(data.get('REDACTED_CONFIG_VALUEId') or '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', identity):
            raise HTTPException(400, 'Неверная подписка')
        portal = await site.peek_subscription_portal_token(token)
        if portal:
            portal = dict(portal)
            if portal.get('client_uuid') and str(portal['client_uuid']) != identity:
                raise HTTPException(403, 'Токен относится к другой подписке')
            session = 'portal:' + str(int(portal['telegram_id']))
        else:
            web = await site.peek_web_auth_token(token)
            web = dict(web) if web else None
            session = (web or {}).get('email', '')
            if not session:
                raise HTTPException(401, 'Ссылка входа истекла. Обновите данные подписки.')
        user = await site.get_user_from_session(session)
        user = dict(user) if user else None
        if not user or int(user.get('is_blocked') or 0):
            raise HTTPException(403, 'Доступ к подписке ограничен')
        ids = {str(user.get(k) or '') for k in ('xui_client_uuid', 'remnawave_short_uuid')}
        if identity not in ids:
            raise HTTPException(403, 'Подписка не принадлежит этому аккаунту')
        if await site.get_setting('bot_maintenance_enabled', '0') == '1':
            raise HTTPException(503, 'Проводятся технические работы. Попробуйте позже.')
        return site, session, user, identity, key

    def bound(self, site, session, path='/cabinet', form=None, method=None):
        """Create a server-signed request for existing handlers, never trust a caller's user_id/cookie."""
        response = Response()
        site.set_session(response, session)
        cookie = response.headers['set-cookie'].split(';', 1)[0]
        parsed = urlsplit(self.public)
        body = urlencode(form or {}).encode()
        headers = [(b'host', parsed.netloc.encode()), (b'cookie', cookie.encode()),
                   (b'x-forwarded-proto', b'https'), (b'content-type', b'application/x-www-form-urlencoded'),
                   (b'content-length', str(len(body)).encode())]
        scope = dict(type='http', http_version='1.1', scheme='https', server=(parsed.hostname, parsed.port or 443),
                     client=('REDACTED_CONFIG_VALUE', 0), method=method or ('POST' if form is not None else 'GET'),
                     path=path, raw_path=path.encode(), query_string=b'', headers=headers, root_path='', app=site.app)
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {'type': 'http.disconnect'}
            sent = True
            return {'type': 'http.request', 'body': body, 'more_body': False}
        return Request(scope, receive)

    async def catalog(self, site, session):
        response = await site.cabinet(self.bound(site, session))
        context = getattr(response, 'context', None)
        if not isinstance(context, dict) or not context.get('user'):
            raise HTTPException(502, 'Не удалось получить тарифы личного кабинета')
        methods = []
        for method in context.get('payment_methods_site', []):
            if method.get('id') in METHODS:
                methods.append({'id': method['id'], 'label': clean(method.get('label') or method['id'], 80)})
        plans = []
        for tariff in context.get('tariffs', [])[:100]:
            available = set(tariff.get('_methods_set') or [])
            allowed = [m for m in methods if m['id'] in available]
            if not allowed:
                continue
            plans.append(dict(id=int(tariff['id']), name=clean(tariff.get('name'), 100),
                              days=int(tariff['days']), deviceLimit=int(tariff.get('limit_ip') or 0),
                              price=money(tariff.get('price')), currency=clean(tariff.get('currency') or 'RUB', 8), methods=allowed))
        return context, methods, plans

    async def limits(self, site, user):
        if await site.get_setting('device_upgrade_enabled', '0') != '1':
            return [], []
        base = str(getattr(site, '_BOT_INTERNAL_URL', '')).rstrip('/')
        if not base:
            return [], []
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            async def options(path):
                try:
                    response = await client.post(base + '/api/' + path + '/options', json={'user_id': int(user['telegram_id'])})
                    data = response.json()
                    if response.status_code != 200 or not data.get('ok') or not data.get('allowed'):
                        return []
                    return [dict(row, _days_left=data.get('days_left'), _occupied=data.get('occupied'))
                            for row in data.get('options', [])[:100] if isinstance(row, dict)]
                except Exception:
                    return []
            up = options('device-upgrade')
            down = options('device-downgrade') if await site.get_setting('device_downgrade_enabled', '1') == '1' else asyncio.sleep(0, result=[])
            upgrades, downgrades = await asyncio.gather(up, down)
        def rows(options, paid):
            result = []
            for option in options:
                try:
                    limit = int(option['new_limit'])
                    if not 0 < limit <= 1000000:
                        continue
                    row = {'newLimit': limit, 'currency': 'RUB'}
                    if paid:
                        row['price'] = money(option['price'])
                    for original, exported in (('_days_left', 'daysLeft'), ('_occupied', 'occupied')):
                        if option.get(original) is not None and int(option[original]) >= 0:
                            row[exported] = int(option[original])
                    if option.get('monthly_price') is not None and int(option.get('monthly_days') or 0) > 0:
                        row['renewalPrice'] = money(option['monthly_price'])
                        row['renewalDays'] = int(option['monthly_days'])
                    result.append(row)
                except (ValueError, TypeError, KeyError, HTTPException):
                    continue
            return sorted(result, key=lambda row: row['newLimit'])
        return rows(upgrades, True), rows(downgrades, False)

    def device_id(self, site, identity, hwid):
        key = getattr(site, 'SESSION_SECRET', None)
        key = str(key).encode() if key else self.fallback_device_key
        return hmac.new(key, (identity + '\0' + hwid).encode(), hashlib.sha256).hexdigest()

    async def device_rows(self, site, session):
        response = await site.api_my_devices(self.bound(site, session, '/api/my-devices'))
        raw = json.loads(response.body)
        if response.status_code != 200 or not raw.get('ok') or not isinstance(raw.get('devices'), list):
            raise HTTPException(502, 'Не удалось обновить список устройств')
        return raw

    async def registration(self, site, user):
        """Return the owner's login contact, only after REDACTED_CONFIG_VALUE-scoped auth."""
        email = str(user.get('email') or '').strip()
        email = email if len(email) <= 254 and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email) else ''
        kind = str(user.get('registration_type') or '').strip().lower()
        website = kind in ('site', 'website', 'web', 'email', 'google', 'yandex')
        telegram = kind in ('telegram', 'tg', 'bot')
        if not website and not telegram and email:
            # The website distinguishes its registrations from bot users with linked email.
            lookup = getattr(site, 'get_web_user_by_email', None)
            if not callable(lookup):
                return dict(kind='unknown')
            try:
                web = await lookup(email)
                web = dict(web) if web else None
            except Exception:
                return dict(kind='unknown')
            if web and str(web.get('telegram_id')) != str(user.get('telegram_id')):
                return dict(kind='unknown')
            website = web is not None
        if website:
            return dict(kind='website', email=email)
        # In users, real_username is the Telegram handle; username is a display name.
        username = str(user.get('real_username') or user.get('telegram_username') or '').strip().lstrip('@')
        if not re.fullmatch(r'[A-Za-z0-9_]{1,64}', username):
            username = ''
        return dict(kind='telegram', username=username)

    async def account(self, request, data, auth):
        site, session, user, identity, _ = auth
        async def devices():
            try:
                raw = await self.device_rows(site, session)
                output = []
                current = request.headers.get('x-hwid', '').strip().lower()
                can_delete = raw.get('can_delete_devices') is True and callable(getattr(site, 'api_delete_device', None))
                for row in raw.get('devices', [])[:200]:
                    if not isinstance(row, dict):
                        continue
                    name = row.get('custom_name') or row.get('model') or row.get('os') or 'Устройство'
                    description = ' · '.join(clean(row.get(k), 80) for k in ('model', 'os', 'os_version') if row.get(k))
                    hwid = str(row.get('hwid') or '')
                    valid = bool(re.fullmatch(r'[A-Za-z0-9_.:-]{4,128}', hwid))
                    output.append(dict(name=clean(name, 100), description=description[:180],
                                       id=self.device_id(site, identity, hwid) if valid else '', canDelete=can_delete and valid,
                                       current=bool(current and hwid.strip().lower() == current)))
                return max(int(raw.get('count', len(output))), len(output)), output, can_delete
            except Exception:
                return -1, [], False
        (context, methods, plans), (count, names, can_delete), (up, down) = await asyncio.gather(self.catalog(site, session), devices(), self.limits(site, user))
        return dict(ok=True, schema=1, subscriptionId=identity, registration=await self.registration(site, user), expiresAt=epoch(user.get('REDACTED_CONFIG_VALUE_end_date')),
                    deviceCount=count, deviceLimit=int(user.get('limit_ip') or 0), devices=names,
                    canDeleteDevices=can_delete, features=dict(deviceRemoval=callable(getattr(site, 'api_delete_device', None)),
                    checkoutDetails=True, timedCheckout=True, limitPreview=True),
                    plans=plans, paymentMethods=methods, upgrades=up, downgrades=down, serverTime=int(time.time()))

    @staticmethod
    def integer(data, key):
        value = data.get(key)
        if type(value) is not int or value <= 0 or value > 1000000:
            raise HTTPException(400, 'Неверный тариф или лимит')
        return value

    async def once(self, request, data, token_hash, run):
        request_id = data.get('requestId', '')
        if not isinstance(request_id, str) or not re.fullmatch(r'[a-fA-F0-9-]{32,64}', request_id) or request.headers.get('idempotency-key') != request_id:
            raise HTTPException(400, 'Неверный идентификатор операции')
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        key = token_hash, request_id
        now = time.monotonic()
        for old, entry in list(self.operations.items()):
            if entry[2].done() and now - entry[0] > 600:
                self.operations.pop(old, None)
        if key in self.operations:
            entry = self.operations[key]
            if entry[1] != digest:
                raise HTTPException(409, 'Идентификатор уже использован для другого действия')
            return await asyncio.shield(entry[2])
        if len(self.operations) >= 256:
            raise HTTPException(429, 'Сервис занят. Повторите позже.')

        task = asyncio.create_task(run())
        self.operations[key] = now, digest, task
        return await asyncio.shield(task)

    async def remove_device(self, request, data, auth):
        site, session, user, identity, token_hash = auth
        if set(data) != {'REDACTED_CONFIG_VALUEId', 'action', 'requestId', 'deviceId'} or data.get('action') != 'removeDevice':
            raise HTTPException(400, 'Неверное действие')
        device_id = data.get('deviceId')
        if not isinstance(device_id, str) or not re.fullmatch(r'[a-f0-9]{64}', device_id):
            raise HTTPException(400, 'Неверное устройство')

        async def run():
            if not callable(getattr(site, 'api_delete_device', None)):
                raise HTTPException(503, 'Удаление доступно в личном кабинете')
            raw = await self.device_rows(site, session)
            if raw.get('can_delete_devices') is not True:
                raise HTTPException(403, 'Удаление устройств сейчас недоступно по правилам вашей подписки')
            hwid = next((str(row.get('hwid') or '') for row in raw['devices'] if isinstance(row, dict)
                         and re.fullmatch(r'[A-Za-z0-9_.:-]{4,128}', str(row.get('hwid') or ''))
                         and hmac.compare_digest(self.device_id(site, identity, str(row['hwid'])), device_id)), None)
            if hwid is None:
                raise HTTPException(404, 'Устройство не найдено. Обновите список.')
            response = await site.api_delete_device(hwid, self.bound(site, session, '/api/my-devices/' + hwid, method='DELETE'))
            result = json.loads(response.body)
            if response.status_code != 200 or result.get('ok') is not True:
                messages = {403: 'Удаление устройств недоступно по правилам подписки',
                            404: 'Устройство уже удалено. Обновите список.'}
                raise HTTPException(response.status_code if response.status_code in (401, 403, 404) else 502,
                                    messages.get(response.status_code, 'Не удалось удалить устройство. Попробуйте позже.'))
            return dict(ok=True, removed=True, deviceId=device_id)
        return await self.once(request, data, token_hash, run)

    async def mutate(self, request, data, auth, limit_route=False):
        site, session, user, identity, token_hash = auth
        action = data.get('action')
        expected = {'REDACTED_CONFIG_VALUEId', 'action', 'requestId', 'newLimit'} if limit_route else {'REDACTED_CONFIG_VALUEId', 'action', 'requestId', 'method', 'planId' if action == 'renew' else 'newLimit'}
        if not isinstance(action, str) or set(data) != expected or action not in ({'downgrade'} if limit_route else {'renew', 'upgrade'}):
            raise HTTPException(400, 'Неверное действие')
        if not limit_route and (not isinstance(data.get('method'), str) or data['method'] not in METHODS):
            raise HTTPException(400, 'Неизвестный способ оплаты')

        async def run():
            if action == 'renew':
                plan_id = self.integer(data, 'planId')
                _, _, plans = await self.catalog(site, session)
                plan = next((p for p in plans if p['id'] == plan_id), None)
                if not plan or data['method'] not in {m['id'] for m in plan['methods']}:
                    raise HTTPException(403, 'Тариф или способ оплаты больше недоступен. Обновите данные.')
                quote = dict(kind='renew', optionId=plan_id, method=data['method'], title='Продление подписки', amount=plan['price'], currency=plan['currency'],
                             days=plan['days'], deviceLimit=plan['deviceLimit'],
                             methodLabel=next(m['label'] for m in plan['methods'] if m['id'] == data['method']))
                response = await site.pay(self.bound(site, session, '/pay/' + str(plan_id), {'method': data['method']}), plan_id)
            else:
                new_limit = self.integer(data, 'newLimit')
                up, down = await self.limits(site, user)
                if new_limit not in {o['newLimit'] for o in (down if limit_route else up)}:
                    raise HTTPException(403, 'Этот вариант лимита больше недоступен. Обновите данные.')
                if limit_route:
                    response = await site.cabinet_device_downgrade(self.bound(site, session, '/api/device-downgrade', {'new_limit': new_limit}))
                else:
                    _, methods, _ = await self.catalog(site, session)
                    if data['method'] not in {m['id'] for m in methods}:
                        raise HTTPException(403, 'Способ оплаты недоступен')
                    option = next(o for o in up if o['newLimit'] == new_limit)
                    quote = dict(kind='upgrade', optionId=new_limit, method=data['method'], title='Увеличение лимита', amount=option['price'], currency='RUB',
                                 days=option.get('daysLeft', max(0, (epoch(user.get('REDACTED_CONFIG_VALUE_end_date')) - int(time.time()) + 86399) // 86400)),
                                 deviceLimit=new_limit, methodLabel=next(m['label'] for m in methods if m['id'] == data['method']))
                    for field in ('renewalPrice', 'renewalDays'):
                        if field in option:
                            quote[field] = option[field]
                    response = await site.pay_device_upgrade(self.bound(site, session, '/pay/device-upgrade', {'method': data['method'], 'new_limit': new_limit}))
            result = json.loads(response.body)
            if response.status_code != 200 or not result.get('ok'):
                raise HTTPException(response.status_code if response.status_code >= 400 else 502, clean(result.get('error') or 'Операция не выполнена', 200))
            if limit_route:
                if result.get('applied') is not True:
                    raise HTTPException(502, 'Изменение лимита не подтверждено')
                return {'ok': True, 'applied': True, 'newLimit': int(result.get('new_limit', new_limit))}
            redirect = result.get('redirect', '')
            parsed = urlsplit(redirect)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or len(redirect) > 4096:
                raise HTTPException(502, 'Сервис оплаты не вернул защищённую ссылку')
            now = int(time.time())
            ticket, expires = self.tickets.issue(redirect, now)
            quote.update(createdAt=now, expiresAt=expires, baselineExpiresAt=epoch(user.get('REDACTED_CONFIG_VALUE_end_date')))
            return {'ok': True, 'redirect': self.public + PREFIX + '/checkout/open/' + ticket, 'payment': quote}
        return await self.once(request, data, token_hash, run)


def create_app(site=None, public_origin=None, checkout_path=None):
    adapter = Adapter(site, public_origin, checkout_path)
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            adapter.tickets.close()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.adapter = adapter

    @app.exception_handler(HTTPException)
    async def expected_error(request, error):
        return JSONResponse({'ok': False, 'error': error.detail}, error.status_code,
                            headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})

    @app.middleware('http')
    async def private_responses(request, call_next):
        try:
            response = await asyncio.wait_for(call_next(request), timeout=45)
        except Exception:
            # Never send tracebacks, private URLs, tokens or payment-provider credentials to clients.
            response = JSONResponse({'ok': False, 'error': 'Кабинет временно недоступен'}, 503)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.get(PREFIX + '/health')
    async def health():
        adapter.website()
        return {'ok': True, 'schema': 1, 'adapterVersion': '0.11.10'}

    @app.post(PREFIX + '/account')
    async def account(request: Request):
        data = await adapter.body(request)
        if set(data) != {'REDACTED_CONFIG_VALUEId'}:
            raise HTTPException(400, 'Неверный запрос')
        return await adapter.account(request, data, await adapter.auth(request, data))

    @app.post(PREFIX + '/checkout')
    async def checkout(request: Request):
        data = await adapter.body(request)
        return await adapter.mutate(request, data, await adapter.auth(request, data))

    @app.get(PREFIX + '/checkout/open/{ticket}')
    async def checkout_open(ticket: str):
        destination = adapter.tickets.resolve(ticket, int(time.time()))
        if destination:
            return RedirectResponse(destination, status_code=303)
        return HTMLResponse('''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ClickHide — ссылка истекла</title><body style="margin:0;background:#101522;color:#f2f6fa;font:16px system-ui;display:grid;place-items:center;min-height:100vh"><main style="max-width:360px;padding:28px"><h1 style="color:#41e6bd">Ссылка больше не действует</h1><p>Вернитесь в ClickHide и выберите оплату ещё раз.</p><p style="color:#9ca8b8">Это окно не отменяет платёж, который вы уже завершили.</p></main></body></html>''', status_code=410)

    @app.post(PREFIX + '/devices/remove')
    async def remove_device(request: Request):
        data = await adapter.body(request)
        return await adapter.remove_device(request, data, await adapter.auth(request, data))

    @app.post(PREFIX + '/limit')
    async def limit(request: Request):
        data = await adapter.body(request)
        return await adapter.mutate(request, data, await adapter.auth(request, data), True)
    return app


app = create_app()
