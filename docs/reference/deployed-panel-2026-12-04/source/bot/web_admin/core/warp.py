"""Регистрация Cloudflare WARP → Xray WireGuard outbound."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

WARP_REG_URL = 'https://api.cloudflareclient.com/v0a2158/reg'
WARP_PEER_PUBLIC_KEY = 'REDACTED_SECRET_VALUE='
WARP_ENDPOINT = 'engage.cloudflareclient.com:2408'


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _wireguard_keypair() -> tuple[str, str]:
    key = X25519PrivateKey.generate()
    return _b64(key.private_bytes_raw()), _b64(key.public_key().public_bytes_raw())


def _reserved_from_client_id(client_id: str) -> list[int]:
    raw = (client_id or '').strip()
    if not raw:
        return []
    pad = (-len(raw)) % 4
    try:
        decoded = base64.b64decode(raw + ('=' * pad))
    except Exception:
        return []
    return list(decoded)


def _build_outbound(secret_key: str, cfg: dict[str, Any]) -> dict[str, Any]:
    iface = ((cfg.get('interface') or {}).get('addresses') or {})
    addresses: list[str] = []
    v4 = iface.get('v4')
    v6 = iface.get('v6')
    if v4:
        addresses.append(f'{v4}/32')
    if v6:
        addresses.append(f'{v6}/128')

    peers_raw = cfg.get('peers') or [{}]
    peer = peers_raw[0] if peers_raw else {}
    endpoint = ((peer.get('endpoint') or {}).get('host') or '').strip() or WARP_ENDPOINT
    public_key = (peer.get('public_key') or '').strip() or WARP_PEER_PUBLIC_KEY
    reserved = _reserved_from_client_id(str(cfg.get('client_id') or ''))

    settings: dict[str, Any] = {
        'mtu': 1420,
        'secretKey': secret_key,
        'address': addresses,
        'workers': 2,
        'domainStrategy': 'ForceIP',
        'peers': [{
            'publicKey': public_key,
            'allowedIPs': ['0.0.0.0/0', '::/0'],
            'endpoint': endpoint,
        }],
        'noKernelTun': False,
    }
    if reserved:
        settings['reserved'] = reserved
    return {'tag': 'warp', 'protocol': 'wireguard', 'settings': settings}


async def register_warp() -> dict[str, Any]:
    """Регистрирует устройство WARP в Cloudflare и собирает WireGuard outbound."""
    secret_key, public_key = _wireguard_keypair()
    tos = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    payload = {
        'key': public_key,
        'tos': tos,
        'type': 'PC',
        'model': 'x-ui',
        'name': 'remnamodese',
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            WARP_REG_URL,
            json=payload,
            headers={
                'CF-Client-Version': 'a-7.21-0721',
                'Content-Type': 'application/json',
            },
        )
    if resp.status_code >= 400:
        snippet = (resp.text or '')[:280]
        raise RuntimeError(f'Cloudflare WARP {resp.status_code}: {snippet or "ошибка регистрации"}')
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError('Cloudflare WARP вернул не JSON') from exc
    if not isinstance(data, dict):
        raise RuntimeError('Некорректный ответ Cloudflare WARP')
    cfg = data.get('config')
    if not isinstance(cfg, dict):
        raise RuntimeError('В ответе Cloudflare нет config')
    account = data.get('account') if isinstance(data.get('account'), dict) else {}
    return {
        'outbound': _build_outbound(secret_key, cfg),
        'device_id': str(data.get('id') or ''),
        'license': str(account.get('license') or ''),
    }
