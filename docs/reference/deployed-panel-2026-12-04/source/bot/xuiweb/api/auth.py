"""APP_SECRET и токены из админки."""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request

from .config import get_app_secret
from .token_store import lookup_token_scope, scope_allows


def presented_token(request: Request) -> str:
    """Authorization: Bearer … или заголовок X-App-Secret."""
    auth = (request.headers.get("authorization") or "").strip()
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if not token:
        token = (request.headers.get("x-app-secret") or "").strip()
    return token


async def require_app_secret(request: Request) -> None:
    """APP_SECRET из .env — полные права, изнутри и снаружи.

    Токен из админки: scope read (только GET/HEAD) или full.
    """
    expected = get_app_secret()
    token = presented_token(request)
    if expected and token and hmac.compare_digest(token, expected):
        return

    if token:
        scope = await lookup_token_scope(token)
        if scope_allows(scope, request.method):
            return
        if scope == "read":
            raise HTTPException(status_code=403, detail="Read-only token")
        raise HTTPException(status_code=401, detail="Unauthorized")

    if not expected:
        raise HTTPException(status_code=503, detail="APP_SECRET is not configured in .env")
    raise HTTPException(status_code=401, detail="Unauthorized")
