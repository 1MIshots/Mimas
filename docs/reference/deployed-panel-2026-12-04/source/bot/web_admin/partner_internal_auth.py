"""
Partner internal auth for web_admin (TheTochka bridge).

If request comes from loopback AND X-Partner-Internal-Token matches
WEB_ADMIN_INTERNAL_TOKEN, treat as logged-in admin (skip HTML login).

Install: copy this file to $BOT_ROOT/web_admin/ and inject one call into
_admin_auth_guard (see inject-webadmin-partner-auth.sh).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _is_loopback(addr: str | None) -> bool:
    a = (addr or "").strip()
    return a in ("REDACTED_CONFIG_VALUE", "::1", "localhost") or a.startswith("127.")


def _token_from_env_file() -> str:
    """Fallback when vpn-webadmin unit has no EnvironmentFile for .env.partner."""
    bot_root = Path(os.environ.get("BOT_ROOT") or "/root/bot")
    for path in (
        bot_root / ".env.partner",
        Path("/root/bot/.env.partner"),
        Path(os.environ.get("PARTNER_ENV_FILE") or "").expanduser() if os.environ.get("PARTNER_ENV_FILE") else None,
    ):
        if path is None or not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("WEB_ADMIN_INTERNAL_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def expected_internal_token() -> str:
    return (os.environ.get("WEB_ADMIN_INTERNAL_TOKEN") or "").strip() or _token_from_env_file()


def apply_partner_internal_auth(request: Any, session: Any) -> bool:
    """
    Returns True if session was filled and the request should proceed as authenticated.
    """
    token_expected = expected_internal_token()
    if not token_expected:
        return False
    remote = getattr(request, "remote_addr", None) or ""
    try:
        remote = request.headers.get("X-Real-IP") or remote
    except Exception:
        pass
    try:
        peer = request.scope.get("client")[0] if hasattr(request, "scope") else remote
    except Exception:
        peer = remote
    if not (_is_loopback(str(peer)) or _is_loopback(str(remote))):
        return False
    got = ""
    try:
        got = (request.headers.get("X-Partner-Internal-Token") or "").strip()
    except Exception:
        return False
    if not got or got != token_expected:
        return False
    try:
        session["admin_user_id"] = session.get("admin_user_id") or "partner-bridge"
        session["admin_role"] = "admin"
        session.permanent = True
    except Exception:
        return False
    return True
