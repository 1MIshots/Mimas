"""Telegram Free: профиль Xray ноды → конфиг ApplyConfig, пользователи, порты фаервола, шаблоны ссылок."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from typing import Any
from urllib.parse import quote, urlencode

CLIENT_PROTOCOLS = ('vless', 'trojan')
LOOPBACK = ('REDACTED_CONFIG_VALUE', '::1', 'localhost')
UUID_PLACEHOLDER = '{uuid}'
VISION = 'xtls-rprx-vision'


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _stream(ib: dict) -> dict:
    return _dict(ib.get('streamSettings'))


def _network(ib: dict) -> str:
    net = str(_stream(ib).get('network') or 'tcp').lower()
    return 'tcp' if net == 'raw' else net


def _security(ib: dict) -> str:
    return str(_stream(ib).get('security') or 'none').lower()


def _is_public(ib: dict) -> bool:
    listen = str(ib.get('listen') or '').strip().lower()
    return listen not in LOOPBACK and not listen.startswith('/') and not listen.startswith('@')


def client_inbounds(profile: dict) -> list[dict]:
    """Инбаунды, в которые нода пускает клиентов «на горячую»: VLESS и Trojan с тегом."""
    return [
        ib for ib in (profile.get('inbounds') or [])
        if isinstance(ib, dict) and ib.get('tag') and str(ib.get('protocol') or '').lower() in CLIENT_PROTOCOLS
    ]


def vless_flow(ib: dict) -> str:
    """flow клиента: как у образца в профиле, иначе Vision для TCP с REALITY/TLS."""
    for c in _dict(ib.get('settings')).get('clients') or []:
        if isinstance(c, dict) and 'flow' in c:
            return str(c.get('flow') or '')
    if _network(ib) == 'tcp' and _security(ib) in ('reality', 'tls'):
        return VISION
    return ''


def user_entry(ib: dict, telegram_id: int, user_uuid: str) -> dict[str, Any]:
    email = str(telegram_id)
    if str(ib.get('protocol')).lower() == 'trojan':
        return {'email': email, 'password': user_uuid}
    entry: dict[str, Any] = {'email': email, 'id': user_uuid}
    flow = vless_flow(ib)
    if flow:
        entry['flow'] = flow
    return entry


def users_by_inbound(profile: dict, users: list[tuple[int, str]]) -> dict[str, list[dict]]:
    return {ib['tag']: [user_entry(ib, tid, uid) for tid, uid in users] for ib in client_inbounds(profile)}


def build_node_config(profile: dict, users: list[tuple[int, str]]) -> dict[str, Any]:
    """Полный конфиг для ApplyConfig: профиль + клиенты. Блоки api/stats нода дописывает сама."""
    cfg = copy.deepcopy(profile)
    cfg.pop('api', None)
    cfg.pop('stats', None)
    cfg['inbounds'] = [
        ib for ib in (cfg.get('inbounds') or [])
        if isinstance(ib, dict) and not (ib.get('tag') == 'api' and str(ib.get('protocol')) in ('dokodemo-door', 'tunnel'))
    ]
    entries = users_by_inbound(cfg, users)
    for ib in cfg['inbounds']:
        if ib.get('tag') in entries:
            settings = ib.setdefault('settings', {})
            settings['clients'] = entries[ib['tag']]
            if str(ib.get('protocol')).lower() == 'vless':
                settings.setdefault('decryption', 'none')
    return cfg


def profile_hash(profile: dict) -> str:
    raw = json.dumps(profile, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _ports(value) -> list[str]:
    """port инбаунда: 443, "443", "1000-2000", "80,443" → ["443", "1000-2000", ...]."""
    out = []
    for part in str(value or '').replace(' ', '').split(','):
        if part and all(p.isdigit() for p in part.split('-')) and part.count('-') <= 1:
            out.append(part)
    return out


def firewall_ports(profile: dict) -> tuple[list[str], list[str]]:
    tcp: list[str] = []
    udp: list[str] = []
    for ib in profile.get('inbounds') or []:
        if not isinstance(ib, dict) or not _is_public(ib) or ib.get('port') in (None, ''):
            continue
        proto = str(ib.get('protocol') or '').lower()
        net = _network(ib)
        target = udp if proto in ('hysteria', 'wireguard') or net in ('kcp', 'mkcp', 'hysteria', 'quic') else tcp
        for p in _ports(ib.get('port')):
            if p not in target:
                target.append(p)
    return tcp, udp


DOMAIN_CERT_DIRS = ('/etc/proxy-node/tls/', '/etc/letsencrypt/')


def uses_domain_cert(profile: dict) -> bool:
    """TLS-инбаунд на сертификате домена из установщика tgfree: для продления certbot нужен порт 80."""
    for ib in profile.get('inbounds') or []:
        if not isinstance(ib, dict) or _security(ib) != 'tls':
            continue
        for cert in _dict(_stream(ib).get('tlsSettings')).get('certificates') or []:
            path = str(_dict(cert).get('certificateFile') or '')
            if path.startswith(DOMAIN_CERT_DIRS):
                return True
    return False


def reality_public_key(private_key: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    raw = base64.urlsafe_b64decode(private_key.strip() + '=' * (-len(private_key.strip()) % 4))
    pub = X25519PrivateKey.from_private_bytes(raw).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.urlsafe_b64encode(pub).decode().rstrip('=')


def _transport_params(ib: dict) -> dict[str, str]:
    st = _stream(ib)
    net = _network(ib)
    params: dict[str, str] = {}
    if net == 'xhttp':
        xs = _dict(st.get('xhttpSettings'))
        extra = _dict(xs.get('extra'))
        for key in ('path', 'host', 'mode'):
            val = xs.get(key) or extra.get(key)
            if val:
                params[key] = str(val)
    elif net in ('ws', 'httpupgrade'):
        xs = _dict(st.get('wsSettings' if net == 'ws' else 'httpupgradeSettings'))
        if xs.get('path'):
            params['path'] = str(xs['path'])
        host = xs.get('host') or _dict(xs.get('headers')).get('Host')
        if host:
            params['host'] = str(host)
    elif net == 'grpc':
        xs = _dict(st.get('grpcSettings'))
        if xs.get('serviceName'):
            params['serviceName'] = str(xs['serviceName'])
        params['mode'] = 'multi' if xs.get('multiMode') else 'gun'
    return params


def _security_params(ib: dict, host: str) -> dict[str, str]:
    st = _stream(ib)
    sec = _security(ib)
    if sec == 'reality':
        rs = _dict(st.get('realitySettings'))
        private = str(rs.get('privateKey') or '').strip()
        if not private:
            raise ValueError('в REALITY нет privateKey')
        names = [n for n in rs.get('serverNames') or [] if n]
        sids = [s for s in rs.get('shortIds') or [] if isinstance(s, str)]
        hints = _dict(rs.get('settings'))
        params = {
            'security': 'reality',
            'pbk': reality_public_key(private),
            'fp': str(hints.get('fingerprint') or rs.get('fingerprint') or 'chrome'),
            'sni': str(hints.get('serverName') or '') or (names[0] if names else ''),
            'sid': next((s for s in sids if s), sids[0] if sids else ''),
        }
        if hints.get('spiderX'):
            params['spx'] = str(hints['spiderX'])
        if rs.get('mldsa65Seed') and rs.get('mldsa65Verify'):
            params['pqv'] = str(rs['mldsa65Verify'])
        return params
    if sec == 'tls':
        ts = _dict(st.get('tlsSettings'))
        hints = _dict(ts.get('settings'))
        params = {
            'security': 'tls',
            'fp': str(hints.get('fingerprint') or ts.get('fingerprint') or 'chrome'),
            'sni': str(ts.get('serverName') or hints.get('serverName') or host),
        }
        if hints.get('allowInsecure') is True:
            params['allowInsecure'] = '1'
        alpn = ts.get('alpn')
        if isinstance(alpn, list) and alpn:
            params['alpn'] = ','.join(str(a) for a in alpn)
        return params
    return {'security': 'none'}


def build_link_templates(profile: dict, host: str, name: str) -> tuple[list[dict[str, str]], list[str]]:
    """Ссылки для клиента с `{uuid}` вместо его UUID. Возвращает (ссылки, предупреждения)."""
    links: list[dict[str, str]] = []
    warnings: list[str] = []
    host = (host or '').strip()
    if not host:
        return [], ['Не задан адрес ноды для ссылок']
    link_host = f'[{host}]' if ':' in host and not host.startswith('[') else host
    candidates = [ib for ib in client_inbounds(profile) if _is_public(ib)]
    for ib in candidates:
        tag = ib['tag']
        ports = _ports(ib.get('port'))
        if not ports:
            warnings.append(f'{tag}: нет порта')
            continue
        port = ports[0].split('-')[0]
        proto = str(ib.get('protocol')).lower()
        settings = _dict(ib.get('settings'))
        if proto == 'vless' and str(settings.get('decryption') or 'none') != 'none':
            warnings.append(f'{tag}: VLESS Encryption — клиентский ключ из профиля не получить, ссылка не создаётся')
            continue
        try:
            params = {'type': _network(ib), **_security_params(ib, host), **_transport_params(ib)}
        except ValueError as e:
            warnings.append(f'{tag}: {e}')
            continue
        if proto == 'vless':
            params = {'encryption': 'none', **params}
            flow = vless_flow(ib)
            if flow:
                params['flow'] = flow
        remark = name if len(candidates) == 1 else f'{name} ({tag})'
        query = urlencode({k: v for k, v in params.items() if v != ''}, quote_via=quote, safe='/,')
        links.append({
            'tag': tag,
            'uri': f'{proto}://{UUID_PLACEHOLDER}@{link_host}:{port}?{query}#{quote(remark)}',
        })
    if not candidates:
        warnings.append('В профиле нет VLESS/Trojan-инбаундов для клиентов')
    return links, warnings
