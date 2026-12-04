"""PIA WireGuard: вход, список серверов и регистрация ключа → Xray outbound.

Поток как в 3x-ui: токен PIA, подписанный каталог, GET /addKey на :1337
с их CA. Пароль не сохраняется. Токен живёт только в памяти процесса админки.
"""
from __future__ import annotations

import asyncio
import base64
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

_TRUST = Path(__file__).resolve().parent / 'pia_trust'
_CA_PEM = (_TRUST / 'ca.rsa.4096.crt').read_bytes()
_LIST_KEY_PEM = (_TRUST / 'serverlist_public_key.pem').read_bytes()

TOKEN_URL = 'REDACTED_CONFIG_VALUE'
SERVER_LIST_URL = 'https://serverlist.piaservers.net/vpninfo/servers/v6'
ADD_KEY_PORT = 1337
TOKEN_TTL_SEC = 24 * 3600
CATALOG_TTL_SEC = 6 * 3600
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/192.0.2.1 Safari/537.36'

_HOST_RE = re.compile(r'^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*$')
_REGION_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_COUNTRY_RE = re.compile(r'^[A-Za-z]{2}$')

_session: dict[str, Any] | None = None
_catalog: tuple[float, list[dict[str, Any]]] | None = None
_proxy_url: str | None = None
_saved_username: str | None = None
_saved_password: str | None = None
_PROXY_SETTING = 'pia_proxy'
_USER_SETTING = 'pia_username'
_PASS_SETTING = 'pia_password'
_REGION_COUNTRY_SETTING = 'pia_region_countries'
_region_country_cache: dict[str, str] | None = None


class PiaError(RuntimeError):
    pass


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _wireguard_keypair() -> tuple[str, str]:
    key = X25519PrivateKey.generate()
    return _b64(key.private_bytes_raw()), _b64(key.public_key().public_bytes_raw())


def _valid_wg_key(value: str) -> bool:
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        return False
    return len(raw) == 32


def _verify_server_list(raw: bytes) -> bytes:
    if not raw or raw[0:1] != b'{':
        raise PiaError('Список серверов PIA без подписи')
    end = raw.rfind(b'}')
    if end < 0 or end == len(raw) - 1:
        raise PiaError('Список серверов PIA без подписи')
    body = raw[:end + 1]
    encoded = b''.join(raw[end + 1:].split())
    try:
        signature = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise PiaError('Подпись списка серверов PIA не читается') from exc
    public_key = serialization.load_pem_public_key(_LIST_KEY_PEM)
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise PiaError('Ключ списка серверов PIA не RSA')
    try:
        public_key.verify(signature, body, padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:
        raise PiaError('Подпись списка серверов PIA не совпала') from exc
    return body


def _parse_regions(payload: bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise PiaError('Список серверов PIA не JSON') from exc
    if not isinstance(data, dict) or not data.get('groups') or not data.get('regions'):
        raise PiaError('Список серверов PIA пустой')
    version = data.get('version')
    allow_v7 = version == 7 or version == '7' or version == 'v7'
    regions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in data.get('regions') or []:
        if not isinstance(raw, dict):
            continue
        region_id = str(raw.get('id') or '')
        name = str(raw.get('name') or '').strip()
        country = str(raw.get('country') or '').upper()
        if not _REGION_RE.fullmatch(region_id) or not name or len(name) > 128:
            continue
        if region_id.lower() in seen or not _COUNTRY_RE.fullmatch(country):
            continue
        if raw.get('geo') is None or raw.get('offline') is None or raw.get('offline'):
            continue
        servers_raw = raw.get('servers') if isinstance(raw.get('servers'), dict) else {}
        wg = servers_raw.get('wg') if isinstance(servers_raw.get('wg'), list) else []
        servers: list[dict[str, str]] = []
        for item in wg:
            if not isinstance(item, dict):
                continue
            hostname = str(item.get('cn') or '').strip()
            if not hostname and allow_v7:
                hostname = str(item.get('hostname') or '').strip()
            ip = str(item.get('ip') or '').strip()
            if not _HOST_RE.fullmatch(hostname):
                continue
            try:
                addr = ipaddress.IPv4Address(ip)
            except ValueError:
                continue
            if int(addr) == 0:
                continue
            servers.append({'hostname': hostname, 'ip': str(addr)})
        if not servers:
            continue
        seen.add(region_id.lower())
        regions.append({
            'id': region_id,
            'name': name,
            'country': country,
            'servers': servers,
        })
    if not regions:
        raise PiaError('В списке PIA нет доступных WireGuard-серверов')
    regions.sort(key=lambda item: (item['country'], item['name']))
    return regions


_ADDKEY_CIPHERS = (
    'ECDHE-RSA-AES128-GCM-SHA256:'
    'ECDHE-RSA-AES256-GCM-SHA384:'
    'ECDHE-RSA-CHACHA20-POLY1305:'
    '@SECLEVEL=0'
)


def _addkey_ssl_context() -> ssl.SSLContext:
    """TLS к :1337. Доверяем только CA PIA.

    SNI не отправляем: с именем сервера рукопожатие обрывается, без имени
    сервер отдаёт свой сертификат. Имя сверяем сами, цепочку проверяет CA.
    Корень PIA — SHA-1 и без critical Basic Constraints, поэтому SECLEVEL=0
    и без VERIFY_X509_STRICT. Верхняя граница — TLS 1.2: так сервер отвечает.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=_CA_PEM.decode('ascii'))
    ctx.set_ciphers(_ADDKEY_CIPHERS)
    strict = getattr(ssl, 'VERIFY_X509_STRICT', 0)
    if strict:
        ctx.verify_flags &= ~strict
    return ctx


def _peer_names(sock: ssl.SSLSocket) -> set[str]:
    cert = sock.getpeercert() or {}
    names: set[str] = set()
    for rdn in cert.get('subject') or ():
        for key, value in rdn:
            if key == 'commonName' and value:
                names.add(str(value))
    for kind, value in cert.get('subjectAltName') or ():
        if kind == 'DNS' and value:
            names.add(str(value))
    return names


async def _regions() -> list[dict[str, Any]]:
    global _catalog
    now = time.time()
    if _catalog and now - _catalog[0] < CATALOG_TTL_SEC:
        return _catalog[1]
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=False) as client:
            resp = await client.get(
                SERVER_LIST_URL,
                headers={'Accept': 'application/json, text/plain;q=0.9', 'User-Agent': USER_AGENT},
            )
    except httpx.TimeoutException as exc:
        raise PiaError('Список серверов PIA не ответил вовремя') from exc
    except httpx.HTTPError as exc:
        raise PiaError('Нет соединения со списком серверов PIA') from exc
    if resp.status_code != 200:
        raise PiaError(f'Список серверов PIA: HTTP {resp.status_code}')
    body = _verify_server_list(resp.content[: 8 << 20])
    parsed = _parse_regions(body)
    _catalog = (now, parsed)
    try:
        await _remember_region_countries(parsed)
    except Exception:
        pass
    return parsed


async def _region_countries() -> dict[str, str]:
    """Регион → страна за всё время. Нужна, когда регион уже пропал из каталога."""
    global _region_country_cache
    if _region_country_cache is None:
        try:
            data = json.loads(await _read_setting(_REGION_COUNTRY_SETTING) or '{}')
        except json.JSONDecodeError:
            data = {}
        _region_country_cache = {
            str(k).lower(): str(v).upper() for k, v in (data.items() if isinstance(data, dict) else [])
            if _REGION_RE.fullmatch(str(k)) and _COUNTRY_RE.fullmatch(str(v))
        }
    return _region_country_cache


async def _remember_region_countries(regions: list[dict[str, Any]]) -> None:
    known = await _region_countries()
    changed = False
    for region in regions:
        key = str(region['id']).lower()
        if known.get(key) != region['country']:
            known[key] = region['country']
            changed = True
    if changed:
        await _write_setting(_REGION_COUNTRY_SETTING, json.dumps(known, sort_keys=True))


def _session_ok() -> dict[str, Any] | None:
    if not _session:
        return None
    if time.time() >= float(_session.get('expires_at') or 0):
        return None
    return _session


def account_view() -> dict[str, str] | None:
    current = _session_ok()
    if not current:
        return None
    username = str(current.get('username') or '')
    return {'username': username, 'accountHint': username}


async def _read_setting(key: str) -> str:
    from app_config import app_conf
    await app_conf.load_settings()
    return str(app_conf.get(key, '') or '').strip()


async def _write_setting(key: str, value: str) -> None:
    from db_helpers import async_update_setting
    await async_update_setting(key, value)
    try:
        from app_config import app_conf
        await app_conf.load_settings()
    except Exception:
        pass


async def saved_credentials() -> dict[str, Any]:
    """Логин можно показать в форме. Пароль и адрес прокси наружу не отдаём."""
    global _saved_username, _saved_password
    if _saved_username is None:
        _saved_username = await _read_setting(_USER_SETTING)
    if _saved_password is None:
        _saved_password = await _read_setting(_PASS_SETTING)
    return {
        'username': _saved_username,
        'hasPassword': bool(_saved_password),
        'hasProxy': bool(await current_proxy_url()),
    }


async def save_credentials(username: str, password: str) -> None:
    global _saved_username, _saved_password
    username = (username or '').strip()
    password = password or ''
    if len(username) > 256 or len(password) > 1024:
        raise PiaError('Слишком длинный логин или пароль PIA')
    _saved_username = username
    _saved_password = password
    await _write_setting(_USER_SETTING, username)
    await _write_setting(_PASS_SETTING, password)


async def clear_saved() -> None:
    """Стирает логин, пароль, прокси и токен текущей сессии."""
    global _saved_username, _saved_password
    logout()
    _saved_username = ''
    _saved_password = ''
    await _write_setting(_USER_SETTING, '')
    await _write_setting(_PASS_SETTING, '')
    await save_proxy('', clear=True)


async def login(username: str, password: str, proxy_url: str | None = None) -> dict[str, str]:
    global _session
    await saved_credentials()
    username = (username or '').strip() or (_saved_username or '')
    password = password or (_saved_password or '')
    if not username or not password or len(username) > 256 or len(password) > 1024:
        raise PiaError('Введите логин и пароль PIA')
    if proxy_url and str(proxy_url).strip():
        await save_proxy(str(proxy_url))
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=False) as client:
        resp = await client.post(
            TOKEN_URL,
            files={
                'username': (None, username),
                'password': (None, password),
            },
            headers={'Accept': 'application/json', 'User-Agent': USER_AGENT},
        )
    if resp.status_code in (401, 403):
        raise PiaError('PIA отклонил логин или пароль')
    if resp.status_code != 200:
        raise PiaError(f'Вход в PIA: HTTP {resp.status_code}')
    try:
        payload = resp.json()
    except Exception as exc:
        raise PiaError('PIA вернул не JSON') from exc
    token = str((payload or {}).get('token') or '').strip() if isinstance(payload, dict) else ''
    if len(token) < 16:
        raise PiaError('PIA не выдал токен')
    _session = {
        'username': username,
        'token': token,
        'expires_at': time.time() + TOKEN_TTL_SEC,
    }
    await save_credentials(username, password)
    return {'username': username, 'accountHint': username}


def logout() -> None:
    global _session
    _session = None


async def countries() -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[str] = []
    for region in await _regions():
        code = region['country']
        if code in seen:
            continue
        seen.add(code)
        out.append(code)
    return [{'code': code} for code in sorted(out)]


async def servers(country_code: str) -> dict[str, Any]:
    code = (country_code or '').strip().upper()
    if not _COUNTRY_RE.fullmatch(code):
        raise PiaError('Выберите страну')
    regions = []
    items = []
    for region in await _regions():
        if region['country'] != code:
            continue
        regions.append({'id': region['id'], 'name': region['name']})
        for server in region['servers']:
            items.append({
                'hostname': server['hostname'],
                'regionId': region['id'],
                'regionName': region['name'],
                'tag': _outbound_tag(region['id'], server['hostname']),
            })
    regions.sort(key=lambda item: item['name'])
    return {'regions': regions, 'servers': items}


def _tag_part(value: str, strip_domain: bool) -> str:
    text = (value or '').strip().lower()
    if strip_domain and '.' in text:
        text = text.split('.', 1)[0]
    return text.replace('_', '-')


def _outbound_tag(region_id: str, hostname: str) -> str:
    region = _tag_part(region_id, False)
    server = _tag_part(hostname, True)
    if not region:
        return f'pia-{server}'
    return f'pia-{region}-{server}'


def _find_server(
    hostname: str,
    regions: list[dict[str, Any]],
    region_id: str = '',
) -> tuple[dict[str, Any], dict[str, str]]:
    """Имя вроде Server-12749-0a есть сразу в нескольких странах, IP у них разные.

    Без региона первое совпадение — Азербайджан, он раньше Грузии и Казахстана по алфавиту.
    """
    wanted = (hostname or '').strip()
    wanted_region = (region_id or '').strip().lower()
    matches: list[tuple[dict[str, Any], dict[str, str]]] = []
    for region in regions:
        for server in region['servers']:
            tag = _outbound_tag(region['id'], server['hostname'])
            if server['hostname'] == wanted or tag == wanted:
                matches.append((region, server))
    if wanted_region:
        for region, server in matches:
            if str(region['id']).lower() == wanted_region:
                return region, server
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise PiaError('Этот сервер есть в нескольких странах. Выберите страну ещё раз.')
    raise PiaError('Сервер PIA не найден')


def _parse_proxy(value: str) -> dict[str, Any]:
    raw = (value or '').strip()
    if '://' not in raw:
        raw = 'socks5://' + raw
    parsed = urlparse(raw)
    scheme = (parsed.scheme or '').lower()
    if scheme in ('socks', 'socks5', 'socks5h'):
        kind = 'socks5'
    elif scheme == 'http':
        kind = 'http'
    else:
        raise PiaError('Прокси: укажите http://хост:порт или socks5://хост:порт')
    if not parsed.hostname or not parsed.port:
        raise PiaError('Прокси: нужен хост и порт')
    return {
        'scheme': kind,
        'host': parsed.hostname,
        'port': int(parsed.port),
        'user': unquote(parsed.username or ''),
        'password': unquote(parsed.password or ''),
    }


def proxy_hint(value: str) -> str:
    raw = (value or '').strip()
    if not raw:
        return ''
    item = _parse_proxy(raw)
    auth = '***@' if item['user'] else ''
    return f"{item['scheme']}://{auth}{item['host']}:{item['port']}"


async def current_proxy_url() -> str:
    global _proxy_url
    if _proxy_url is None:
        from app_config import app_conf
        await app_conf.load_settings()
        _proxy_url = str(app_conf.get(_PROXY_SETTING, '') or '').strip()
    return _proxy_url


async def save_proxy(value: str, *, clear: bool = False) -> str:
    global _proxy_url
    if clear:
        stored = ''
    else:
        stored = (value or '').strip()
        if not stored:
            return proxy_hint(await current_proxy_url())
        _parse_proxy(stored)
    _proxy_url = stored
    from db_helpers import async_update_setting
    await async_update_setting(_PROXY_SETTING, stored)
    try:
        from app_config import app_conf
        await app_conf.load_settings()
    except Exception:
        pass
    return proxy_hint(stored)


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = b''
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise PiaError('Прокси закрыл соединение')
        data += chunk
    return data


def _http_connect(sock: socket.socket, proxy: dict[str, Any], ip: str, port: int) -> None:
    headers = f'CONNECT {ip}:{port} HTTP/1.1\r\nHost: {ip}:{port}\r\n'
    if proxy['user']:
        token = base64.b64encode(f"{proxy['user']}:{proxy['password']}".encode()).decode('ascii')
        headers += f'Proxy-Authorization: Basic {token}\r\n'
    sock.sendall((headers + '\r\n').encode('ascii'))
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = sock.recv(1024)
        if not chunk:
            raise PiaError('HTTP-прокси закрыл соединение')
        data += chunk
        if len(data) > 8192:
            break
    line = data.split(b'\r\n', 1)[0].decode('latin1', 'replace')
    parts = line.split()
    if len(parts) < 2 or parts[1] != '200':
        raise PiaError('HTTP-прокси не открыл соединение до PIA')


def _socks5_connect(sock: socket.socket, proxy: dict[str, Any], ip: str, port: int) -> None:
    user = proxy['user'].encode()
    password = proxy['password'].encode()
    sock.sendall(b'\x05\x01' + (b'\x02' if user else b'\x00'))
    method = _recv_exact(sock, 2)
    if method[0] != 5:
        raise PiaError('Прокси ответил не SOCKS5')
    if method[1] == 2:
        if not user or len(user) > 255 or len(password) > 255:
            raise PiaError('SOCKS5: нужен логин и пароль короче 255 байт')
        sock.sendall(b'\x01' + bytes([len(user)]) + user + bytes([len(password)]) + password)
        auth = _recv_exact(sock, 2)
        if auth[1] != 0:
            raise PiaError('SOCKS5 отклонил логин или пароль')
    elif method[1] != 0:
        raise PiaError('SOCKS5 не принял способ входа')
    try:
        addr = socket.inet_aton(ip)
    except OSError as exc:
        raise PiaError('Неверный адрес сервера PIA') from exc
    sock.sendall(b'\x05\x01\x00\x01' + addr + int(port).to_bytes(2, 'big'))
    head = _recv_exact(sock, 4)
    if head[1] != 0:
        raise PiaError('SOCKS5 не открыл соединение до PIA')
    if head[3] == 1:
        _recv_exact(sock, 6)
    elif head[3] == 3:
        _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
    elif head[3] == 4:
        _recv_exact(sock, 18)


def _open_tcp(ip: str, proxy: dict[str, Any] | None) -> socket.socket:
    if not proxy:
        return socket.create_connection((ip, ADD_KEY_PORT), 12)
    sock = socket.create_connection((proxy['host'], proxy['port']), 12)
    sock.settimeout(20)
    try:
        if proxy['scheme'] == 'http':
            _http_connect(sock, proxy, ip, ADD_KEY_PORT)
        else:
            _socks5_connect(sock, proxy, ip, ADD_KEY_PORT)
    except Exception:
        sock.close()
        raise
    return sock


def _tls_fail(exc: Exception) -> PiaError:
    reason = str(getattr(exc, 'reason', '') or exc.__class__.__name__)
    if 'pt=' in reason or len(reason) > 160:
        reason = exc.__class__.__name__
    return PiaError(f'Сервер PIA не завершил TLS на порту 1337 ({reason})')


def _register_once(ip: str, hostname: str, token: str, public_key: str, send_sni: bool, proxy: dict[str, Any] | None) -> dict[str, Any]:
    ctx = _addkey_ssl_context()

    class _Pinned(http.client.HTTPSConnection):
        def connect(self):
            raw = _open_tcp(ip, proxy)
            try:
                if send_sni:
                    self.sock = ctx.wrap_socket(raw, server_hostname=hostname)
                else:
                    self.sock = ctx.wrap_socket(raw)
            except Exception:
                raw.close()
                raise
            if hostname not in _peer_names(self.sock):
                raise PiaError('Сертификат PIA выдан на другое имя сервера')

    query = urlencode({'pt': token, 'pubkey': public_key})
    conn = _Pinned(hostname, ADD_KEY_PORT, context=ctx, timeout=12)
    try:
        conn.request(
            'GET',
            f'/addKey?{query}',
            headers={'Accept': 'application/json', 'User-Agent': USER_AGENT},
        )
        resp = conn.getresponse()
        raw = resp.read(64 * 1024)
        status = resp.status
    finally:
        conn.close()
    if status in (401, 403):
        logout()
        raise PiaError('Токен PIA отклонён. Войдите снова.')
    if status != 200:
        raise PiaError(f'Регистрация ключа PIA: HTTP {status}')
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PiaError('PIA вернул не JSON при регистрации ключа') from exc
    return payload


def _register_key_sync(ip: str, hostname: str, token: str, public_key: str, proxy: dict[str, Any] | None) -> dict[str, Any]:
    last: Exception | None = None
    for send_sni in (False, True):
        try:
            payload = _register_once(ip, hostname, token, public_key, send_sni, proxy)
            break
        except PiaError as exc:
            if 'Токен' in str(exc) or 'HTTP' in str(exc) or 'JSON' in str(exc):
                raise
            last = exc
        except ssl.SSLCertVerificationError as exc:
            raise PiaError('Сертификат сервера PIA не совпал с их корневым CA') from exc
        except (ssl.SSLError, TimeoutError, OSError) as exc:
            last = _tls_fail(exc)
    else:
        raise last or PiaError('Сервер PIA не завершил TLS на порту 1337')
    if not isinstance(payload, dict) or payload.get('status') != 'OK':
        raise PiaError('Сервер PIA отклонил регистрацию ключа')
    peer_ip = str(payload.get('peer_ip') or '').strip()
    if '/' not in peer_ip:
        try:
            ipaddress.IPv4Address(peer_ip)
        except ValueError as exc:
            raise PiaError('PIA вернул неверный адрес клиента') from exc
        peer_ip = f'{peer_ip}/32'
    else:
        try:
            prefix = ipaddress.IPv4Network(peer_ip, strict=False)
        except ValueError as exc:
            raise PiaError('PIA вернул неверный адрес клиента') from exc
        if prefix.prefixlen != 32:
            raise PiaError('PIA вернул неверный адрес клиента')
        peer_ip = f'{prefix.network_address}/32'
    server_key = str(payload.get('server_key') or '').strip()
    if not _valid_wg_key(server_key):
        raise PiaError('PIA вернул неверный ключ сервера')
    try:
        server_ip = str(ipaddress.IPv4Address(str(payload.get('server_ip') or '').strip()))
    except ValueError as exc:
        raise PiaError('PIA вернул неверный адрес сервера') from exc
    try:
        server_port = int(payload.get('server_port') or 0)
    except (TypeError, ValueError) as exc:
        raise PiaError('PIA вернул неверный порт сервера') from exc
    if server_port < 1 or server_port > 65535:
        raise PiaError('PIA вернул неверный порт сервера')
    return {
        'address': peer_ip,
        'publicKey': server_key,
        'endpoint': f'{server_ip}:{server_port}',
    }


def build_outbound(tag: str, hostname: str, secret_key: str, registered: dict[str, Any]) -> dict[str, Any]:
    return {
        'tag': tag or f'pia-{hostname}',
        'piaHostname': hostname,
        'protocol': 'wireguard',
        'settings': {
            'secretKey': secret_key,
            'address': [registered['address']],
            'mtu': 1420,
            'noKernelTun': True,
            'peers': [{
                'publicKey': registered['publicKey'],
                'endpoint': registered['endpoint'],
                'allowedIPs': ['0.0.0.0/0'],
                'keepAlive': 25,
            }],
        },
    }


def _is_unreachable(exc: Exception) -> bool:
    """Сервер не ответил на :1337 — можно пробовать соседний. Остальные ошибки окончательные."""
    text = str(exc)
    return 'TLS' in text or 'имя сервера' in text


async def _register_in_region(
    region: dict[str, Any],
    preferred: dict[str, str] | None,
    token: str,
    proxy: dict[str, Any] | None,
) -> tuple[dict[str, str], str, dict[str, Any]]:
    """Ключ на сервере региона: сначала preferred, затем до двух соседних с другим IP."""
    candidates: list[dict[str, str]] = []
    seen_ips: set[str] = set()
    for item in [*([preferred] if preferred else []), *region['servers']]:
        if item['ip'] in seen_ips:
            continue
        seen_ips.add(item['ip'])
        candidates.append(item)
        if len(candidates) == 3:
            break
    secret_key, public_key = _wireguard_keypair()
    last_error: Exception | None = None
    for item in candidates:
        try:
            registered = await asyncio.to_thread(
                _register_key_sync, item['ip'], item['hostname'], token, public_key, proxy,
            )
            return item, secret_key, registered
        except PiaError as exc:
            if not _is_unreachable(exc):
                raise
            last_error = exc
    raise last_error or PiaError('Сервер PIA не завершил TLS на порту 1337')


async def _proxy() -> dict[str, Any] | None:
    url = await current_proxy_url()
    return _parse_proxy(url) if url else None


async def add_key(hostname: str, proxy_url: str | None = None, region_id: str = '') -> dict[str, Any]:
    current = _session_ok()
    if not current:
        raise PiaError('Сначала войдите в аккаунт PIA')
    if proxy_url and str(proxy_url).strip():
        await save_proxy(str(proxy_url))
    region, server = _find_server(hostname, await _regions(), region_id)
    chosen, secret_key, registered = await _register_in_region(region, server, str(current['token']), await _proxy())
    tag = _outbound_tag(region['id'], chosen['hostname'])
    return {
        'tag': tag,
        'hostname': chosen['hostname'],
        'outbound': build_outbound(tag, chosen['hostname'], secret_key, registered),
    }


def is_pia_outbound(ob: Any) -> bool:
    if not isinstance(ob, dict) or str(ob.get('protocol') or '').lower() != 'wireguard':
        return False
    return str(ob.get('tag') or '').lower().startswith('pia-') or bool(ob.get('piaHostname'))


def _endpoint_host(ob: dict[str, Any]) -> str:
    settings = ob.get('settings') if isinstance(ob.get('settings'), dict) else {}
    peers = settings.get('peers') if isinstance(settings.get('peers'), list) else []
    peer = peers[0] if peers and isinstance(peers[0], dict) else {}
    return str(peer.get('endpoint') or '').rsplit(':', 1)[0].strip('[]')


def _locate(
    ob: dict[str, Any], regions: list[dict[str, Any]], known: dict[str, str],
) -> tuple[str, str, str]:
    """(регион, страна, часть тега с сервером). Сначала по тегу, затем по IP endpoint."""
    tag = str(ob.get('tag') or '').lower()
    best_id, best_prefix = '', ''
    for region_id in {*known, *(str(r['id']).lower() for r in regions)}:
        prefix = f'pia-{_tag_part(region_id, False)}-'
        if tag.startswith(prefix) and len(prefix) > len(best_prefix):
            best_id, best_prefix = region_id, prefix
    if best_id:
        country = known.get(best_id) or next((r['country'] for r in regions if str(r['id']).lower() == best_id), '')
        return best_id, country, tag[len(best_prefix):]
    host = _endpoint_host(ob)
    if host:
        for region in regions:
            for server in region['servers']:
                if server['ip'] == host:
                    return str(region['id']).lower(), region['country'], _tag_part(server['hostname'], True)
    return '', '', ''


def _refreshed_outbound(old: dict[str, Any], hostname: str, secret_key: str, registered: dict[str, Any]) -> dict[str, Any]:
    """Тот же аутбаунд с новым ключом: тег, mtu, allowedIPs, keepAlive и прочие поля не трогаем."""
    fresh = build_outbound(str(old.get('tag') or ''), hostname, secret_key, registered)
    out = json.loads(json.dumps(old))
    settings = out.get('settings') if isinstance(out.get('settings'), dict) else None
    if settings is None:
        out['settings'] = fresh['settings']
    else:
        settings['secretKey'] = secret_key
        settings['address'] = [registered['address']]
        peers = settings.get('peers') if isinstance(settings.get('peers'), list) else []
        if peers and isinstance(peers[0], dict):
            peers[0]['publicKey'] = registered['publicKey']
            peers[0]['endpoint'] = registered['endpoint']
            peers[0].pop('preSharedKey', None)
            settings['peers'] = peers[:1]
        else:
            settings['peers'] = fresh['settings']['peers']
    if 'piaHostname' in out:
        out['piaHostname'] = hostname
    return out


async def _ensure_session() -> dict[str, Any]:
    current = _session_ok()
    if current:
        return current
    saved = await saved_credentials()
    if not saved['username'] or not saved['hasPassword']:
        raise PiaError('Сначала войдите в аккаунт PIA')
    await login('', '')
    current = _session_ok()
    if not current:
        raise PiaError('Не удалось войти в PIA')
    return current


async def refresh_outbounds(outbounds: list[Any]) -> list[dict[str, Any]]:
    """Перевыпуск ключей у PIA-аутбаундов профиля.

    Регион тот же → новый ключ там же (прежний сервер, если жив). Региона нет или он не отвечает →
    другой регион той же страны. Страны нет или её не определить → пропуск. Тег всегда прежний.
    """
    if not isinstance(outbounds, list) or not outbounds:
        raise PiaError('Нет PIA-аутбаундов для обновления')
    if len(outbounds) > 50:
        raise PiaError('Не больше 50 аутбаундов за раз')
    current = await _ensure_session()
    regions = await _regions()
    known = await _region_countries()
    by_id = {str(r['id']).lower(): r for r in regions}
    proxy = await _proxy()
    results: list[dict[str, Any]] = []
    relogged = False

    for ob in outbounds:
        tag = str(ob.get('tag') or '') if isinstance(ob, dict) else ''
        item: dict[str, Any] = {'tag': tag}
        results.append(item)
        if not is_pia_outbound(ob):
            item.update(status='skipped', message='Не PIA-аутбаунд')
            continue
        region_id, country, server_part = _locate(ob, regions, known)
        if not region_id and not country:
            item.update(status='skipped', message='Не удалось определить регион и страну по тегу и endpoint')
            continue
        same_country = [r for r in regions if country and r['country'] == country]
        home = by_id.get(region_id)
        if not home and not same_country:
            item.update(status='skipped', country=country,
                        message=f'Страны {country or "?"} больше нет у PIA' if country else 'Регион пропал, страна неизвестна')
            continue
        order = ([home] if home else []) + [r for r in same_country if r is not home]
        preferred = None
        if home and server_part:
            preferred = next((s for s in home['servers'] if _tag_part(s['hostname'], True) == server_part), None)

        last_error = ''
        for region in order:
            try:
                try:
                    chosen, secret_key, registered = await _register_in_region(
                        region, preferred if region is home else None, str(current['token']), proxy)
                except PiaError as exc:
                    if 'Токен' not in str(exc) or relogged:
                        raise
                    relogged = True
                    logout()
                    current = await _ensure_session()
                    chosen, secret_key, registered = await _register_in_region(
                        region, preferred if region is home else None, str(current['token']), proxy)
            except PiaError as exc:
                last_error = str(exc)
                if _is_unreachable(exc):
                    continue
                break
            moved = region is not home
            item.update(
                status='moved' if moved else 'updated',
                country=region['country'],
                region=region['id'],
                regionName=region['name'],
                hostname=chosen['hostname'],
                endpoint=registered['endpoint'],
                outbound=_refreshed_outbound(ob, chosen['hostname'], secret_key, registered),
                message=(f"Регион {region_id or '?'} недоступен — перенесён в {region['name']}"
                         if moved else f"{region['name']} · {chosen['hostname']}"),
            )
            break
        else:
            item.update(status='error', country=country, message=last_error or 'Ни один сервер страны не ответил')
        if 'status' not in item:
            item.update(status='error', country=country, message=last_error or 'Ошибка регистрации ключа')
    return results
