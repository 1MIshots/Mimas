"""
Шаблоны config profile для SSH-установки Remnawave (Node + Profile + Host).
"""

from __future__ import annotations

import secrets
from typing import Any, Dict, Optional, Tuple

VLESS_REALITY_HOST = 'www.amd.com'
VLESS_REALITY_TARGET = 'www.amd.com:443'
VLESS_REALITY_FINGERPRINT = 'firefox'
INBOUND_PORT = 443

LETSENCRYPT_LIVE_DIR = '/etc/letsencrypt/live'

TLS_CIPHER_SUITES = (
    'REDACTED_SECRET_VALUE:'
    'REDACTED_SECRET_VALUE:'
    'REDACTED_SECRET_VALUE:'
    'REDACTED_SECRET_VALUE:'
    'REDACTED_SECRET_VALUE:'
    'REDACTED_SECRET_VALUE'
)

TEMPLATES_NEED_TLS = frozenset({'vless_tcp_tls', 'hysteria_udp_tls', 'vless_ws_tls_cf'})
TEMPLATES_NEED_REALITY = frozenset({'vless_tcp_reality'})
AVAILABLE_TEMPLATES = TEMPLATES_NEED_TLS | TEMPLATES_NEED_REALITY


def random_profile_name() -> str:
    return f'profile-{secrets.token_hex(4)}'


def random_inbound_tag(prefix: str) -> str:
    safe = prefix.replace('-', '_').upper()
    return f'{safe}_{secrets.token_hex(3).upper()}'


def random_short_id(length: int = 8) -> str:
    return secrets.token_hex(length // 2)


def _routing_rules() -> Dict[str, Any]:
    return {
        'rules': [
            {'ip': ['geoip:private'], 'outboundTag': 'BLOCK'},
            {'domain': ['geosite:private'], 'outboundTag': 'BLOCK'},
            {'protocol': ['bittorrent'], 'outboundTag': 'BLOCK'},
        ],
    }


def letsencrypt_cert_paths(domain: str) -> tuple[str, str]:
    base = f'{LETSENCRYPT_LIVE_DIR}/{domain.strip().lower()}'
    return f'{base}/fullchain.pem', f'{base}/privkey.pem'


def _tls_certificate_block(domain: str) -> Dict[str, str]:
    cert_file, key_file = letsencrypt_cert_paths(domain)
    return {
        'certificateFile': cert_file,
        'keyFile': key_file,
    }


def build_vless_tcp_reality_config(
    private_key: str,
    *,
    tag: str | None = None,
) -> Tuple[Dict[str, Any], str]:
    inbound_tag = tag or random_inbound_tag('VLESS_TCP_REALITY')
    short_id = random_short_id(8)
    config: Dict[str, Any] = {
        'log': {'loglevel': 'none'},
        'inbounds': [
            {
                'tag': inbound_tag,
                'port': INBOUND_PORT,
                'listen': '0.0.0.0',
                'protocol': 'vless',
                'settings': {
                    'clients': [],
                    'decryption': 'none',
                },
                'sniffing': {
                    'enabled': True,
                    'destOverride': ['http', 'tls', 'quic'],
                },
                'streamSettings': {
                    'network': 'raw',
                    'security': 'reality',
                    'realitySettings': {
                        'target': VLESS_REALITY_TARGET,
                        'serverNames': [VLESS_REALITY_HOST],
                        'shortIds': ['', short_id],
                        'privateKey': private_key,
                        'fingerprint': VLESS_REALITY_FINGERPRINT,
                    },
                },
            },
        ],
        'outbounds': [
            {'protocol': 'freedom', 'tag': 'DIRECT'},
            {'protocol': 'blackhole', 'tag': 'BLOCK'},
        ],
        'routing': _routing_rules(),
    }
    return config, inbound_tag


def build_vless_tcp_tls_config(
    domain: str,
    *,
    tag: str | None = None,
) -> Tuple[Dict[str, Any], str]:
    inbound_tag = tag or random_inbound_tag('VLESS_TCP_TLS')
    config: Dict[str, Any] = {
        'log': {'loglevel': 'none'},
        'dns': {
            'servers': ['1.1.1.1', '1.0.0.1'],
        },
        'inbounds': [
            {
                'tag': inbound_tag,
                'port': INBOUND_PORT,
                'listen': '0.0.0.0',
                'protocol': 'vless',
                'settings': {
                    'flow': 'xtls-rprx-vision',
                    'clients': [],
                    'decryption': 'none',
                },
                'sniffing': {
                    'enabled': True,
                    'destOverride': ['http', 'tls'],
                },
                'streamSettings': {
                    'network': 'raw',
                    'security': 'tls',
                    'tlsSettings': {
                        'minVersion': '1.3',
                        'certificates': [_tls_certificate_block(domain)],
                        'cipherSuites': TLS_CIPHER_SUITES,
                        'rejectUnknownSni': True,
                    },
                },
            },
        ],
        'outbounds': [
            {'protocol': 'freedom', 'tag': 'DIRECT'},
            {'protocol': 'blackhole', 'tag': 'BLOCK'},
        ],
        'routing': _routing_rules(),
    }
    return config, inbound_tag


def build_hysteria_udp_tls_config(
    domain: str,
    *,
    tag: str | None = None,
) -> Tuple[Dict[str, Any], str]:
    inbound_tag = tag or random_inbound_tag('HYSTERIA_BBR')
    config: Dict[str, Any] = {
        'log': {'loglevel': 'none'},
        'inbounds': [
            {
                'tag': inbound_tag,
                'port': INBOUND_PORT,
                'listen': '0.0.0.0',
                'protocol': 'hysteria',
                'settings': {
                    'clients': [],
                    'version': 2,
                },
                'sniffing': {
                    'enabled': True,
                    'destOverride': ['http', 'tls', 'quic'],
                },
                'streamSettings': {
                    'network': 'hysteria',
                    'security': 'tls',
                    'finalmask': {
                        'quicParams': {
                            'debug': False,
                            'congestion': 'bbr',
                        },
                    },
                    'tlsSettings': {
                        'alpn': ['h3'],
                        'serverName': domain,
                        'certificates': [_tls_certificate_block(domain)],
                    },
                    'hysteriaSettings': {
                        'version': 2,
                    },
                },
            },
        ],
        'outbounds': [
            {'tag': 'DIRECT', 'protocol': 'freedom'},
            {'tag': 'BLOCK', 'protocol': 'blackhole'},
        ],
        'routing': _routing_rules(),
    }
    return config, inbound_tag


def build_vless_ws_tls_cf_config(
    domain: str,
    *,
    tag: str | None = None,
) -> Tuple[Dict[str, Any], str]:
    inbound_tag = tag or random_inbound_tag('VLESS_WS')
    ws_path = '/' + secrets.token_hex(4)
    cert_file, key_file = letsencrypt_cert_paths(domain)
    config: Dict[str, Any] = {
        'log': {'loglevel': 'none'},
        'inbounds': [
            {
                'tag': inbound_tag,
                'port': INBOUND_PORT,
                'listen': '0.0.0.0',
                'protocol': 'vless',
                'settings': {
                    'clients': [],
                    'decryption': 'none',
                },
                'sniffing': {
                    'enabled': True,
                    'destOverride': ['http', 'tls', 'quic'],
                    'routeOnly': True,
                },
                'streamSettings': {
                    'network': 'ws',
                    'security': 'tls',
                    'wsSettings': {
                        'path': ws_path,
                    },
                    'tlsSettings': {
                        'alpn': ['http/1.1'],
                        'settings': {
                            'fingerprint': 'firefox',
                        },
                        'maxVersion': '1.3',
                        'minVersion': '1.2',
                        'serverName': domain,
                        'certificates': [
                            {
                                'usage': 'encipherment',
                                'keyFile': key_file,
                                'ocspStapling': 3600,
                                'oneTimeLoading': False,
                                'certificateFile': cert_file,
                            },
                        ],
                    },
                    'sockopt': {
                        'trustedXForwardedFor': [
                            'CF-Connecting-IP',
                        ],
                    },
                },
            },
        ],
        'outbounds': [
            {'protocol': 'freedom', 'tag': 'DIRECT'},
            {'protocol': 'blackhole', 'tag': 'BLOCK'},
        ],
        'routing': {
            **_routing_rules(),
            'domainStrategy': 'IPIfNonMatch',
        },
    }
    return config, inbound_tag


def build_template_config(
    template_key: str,
    private_key: Optional[str] = None,
    *,
    domain: Optional[str] = None,
    tag: str | None = None,
) -> Tuple[Dict[str, Any], str]:
    if template_key == 'vless_tcp_reality':
        if not private_key:
            raise ValueError('vless_tcp_reality требует private_key')
        return build_vless_tcp_reality_config(private_key, tag=tag)
    if template_key == 'vless_tcp_tls':
        if not domain:
            raise ValueError('vless_tcp_tls требует domain')
        return build_vless_tcp_tls_config(domain, tag=tag)
    if template_key == 'hysteria_udp_tls':
        if not domain:
            raise ValueError('hysteria_udp_tls требует domain')
        return build_hysteria_udp_tls_config(domain, tag=tag)
    if template_key == 'vless_ws_tls_cf':
        if not domain:
            raise ValueError('vless_ws_tls_cf требует domain')
        return build_vless_ws_tls_cf_config(domain, tag=tag)
    raise ValueError(f'Неизвестный шаблон: {template_key}')
