"""Telegram Login via OpenID Connect (oauth.telegram.org)."""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from jwt import PyJWKClient

TELEGRAM_OIDC_ISSUER = 'https://oauth.telegram.org'
TELEGRAM_OIDC_AUTH_URL = 'https://oauth.telegram.org/auth'
TELEGRAM_OIDC_TOKEN_URL = 'REDACTED_CONFIG_VALUE'
TELEGRAM_OIDC_JWKS_URL = 'https://oauth.telegram.org/.well-known/jwks.json'

_jwks_client: PyJWKClient | None = None


def _get_jwks_client() -> PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = PyJWKClient(TELEGRAM_OIDC_JWKS_URL, cache_keys=True, lifespan=3600)
    return _jwks_client


def generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return verifier, challenge


def build_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str = 'openid profile',
) -> str:
    params = {
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': scope,
        'state': state,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
    }
    return f'{TELEGRAM_OIDC_AUTH_URL}?{urlencode(params)}'


async def exchange_code_for_tokens(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict[str, Any]:
    basic = base64.b64encode(f'{client_id}:{client_secret}'.encode()).decode()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            TELEGRAM_OIDC_TOKEN_URL,
            data={
                'grant_type': 'authorization_code',
                'code': code,
                'redirect_uri': redirect_uri,
                'client_id': client_id,
                'code_verifier': code_verifier,
            },
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'Authorization': f'Basic {basic}',
            },
        )
        if resp.status_code != 200:
            raise ValueError(f'token endpoint {resp.status_code}: {resp.text[:300]}')
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError('invalid token response')
        return data


def verify_id_token(id_token: str, *, client_id: str) -> dict[str, Any]:
    signing_key = _get_jwks_client().get_signing_key_from_jwt(id_token)
    payload = jwt.decode(
        id_token,
        signing_key.key,
        algorithms=['RS256', 'ES256', 'EdDSA', 'ES256K'],
        audience=str(client_id),
        issuer=TELEGRAM_OIDC_ISSUER,
        options={'require': ['exp', 'iat', 'sub']},
    )
    if not isinstance(payload, dict):
        raise ValueError('invalid id_token payload')
    return payload


def telegram_id_from_claims(claims: dict[str, Any]) -> int:
    raw_id = claims.get('id', claims.get('sub'))
    if raw_id is None:
        raise ValueError('id_token missing id/sub')
    return int(raw_id)


def profile_from_claims(claims: dict[str, Any]) -> tuple[str, str]:
    username = str(claims.get('preferred_username') or '').strip()
    first_name = str(claims.get('given_name') or '').strip()
    if not first_name:
        name = str(claims.get('name') or '').strip()
        if name:
            first_name = name.split()[0]
    return username, first_name
