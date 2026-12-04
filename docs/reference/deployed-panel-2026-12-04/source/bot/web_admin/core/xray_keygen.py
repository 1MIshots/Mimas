"""Генераторы ключей Xray для редактора профилей Remnawave.

Формат строк совпадает с `xray vlessenc` / `xray mldsa65`:
URL-safe base64 без padding (RawURLEncoding).
"""
from __future__ import annotations

import base64
from typing import Any

from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

DEFAULT_VLESS_HANDSHAKE = 'mlkem768x25519plus'
DEFAULT_VLESS_METHOD = 'native'
DEFAULT_VLESS_SERVER_TICKET = '600s'
DEFAULT_VLESS_CLIENT_TICKET = '0rtt'
DEFAULT_VLESS_PADDING = '100-111-1111.75-0-111.50-0-3333'
VLESS_METHODS = frozenset({'native', 'xorpub', 'random'})


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def generate_mldsa65() -> dict[str, str]:
    """Пара ML-DSA-65 для REALITY: seed (сервер) + verify (клиент)."""
    key = MLDSA65PrivateKey.generate()
    return {
        'seed': _b64url(key.private_bytes_raw()),
        'verify': _b64url(key.public_key().public_bytes_raw()),
    }


def generate_vless_encryption(
    *,
    variant: str = 'x25519',
    method: str = DEFAULT_VLESS_METHOD,
    handshake: str = DEFAULT_VLESS_HANDSHAKE,
    server_ticket: str = DEFAULT_VLESS_SERVER_TICKET,
    client_ticket: str = DEFAULT_VLESS_CLIENT_TICKET,
    padding: bool = True,
) -> dict[str, Any]:
    """Пара decryption/encryption как у `xray vlessenc` (с padding как в панели)."""
    method = method if method in VLESS_METHODS else DEFAULT_VLESS_METHOD
    handshake = (handshake or DEFAULT_VLESS_HANDSHAKE).strip() or DEFAULT_VLESS_HANDSHAKE
    server_ticket = (server_ticket or DEFAULT_VLESS_SERVER_TICKET).strip() or DEFAULT_VLESS_SERVER_TICKET
    client_ticket = (client_ticket or DEFAULT_VLESS_CLIENT_TICKET).strip() or DEFAULT_VLESS_CLIENT_TICKET

    if variant == 'mlkem768':
        kem = MLKEM768PrivateKey.generate()
        server_key = _b64url(kem.private_bytes_raw())
        client_key = _b64url(kem.public_key().public_bytes_raw())
        auth = 'mlkem768'
    else:
        xk = X25519PrivateKey.generate()
        server_key = _b64url(xk.private_bytes_raw())
        client_key = _b64url(xk.public_key().public_bytes_raw())
        auth = 'x25519'

    dec = [handshake, method, server_ticket]
    enc = [handshake, method, client_ticket]
    if padding:
        dec.extend(DEFAULT_VLESS_PADDING.split('.'))
        enc.extend(DEFAULT_VLESS_PADDING.split('.'))
    dec.append(server_key)
    enc.append(client_key)
    return {
        'variant': auth,
        'method': method,
        'decryption': '.'.join(dec),
        'encryption': '.'.join(enc),
    }
