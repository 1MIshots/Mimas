"""Выпуск токенов xuiweb/api из админки. Секрет в базе не хранится."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from web_admin.async_db import async_execute_db, async_query_db, get_db_connection

_MSK = ZoneInfo("Europe/Moscow")
_SCOPES = {"read": "Только чтение", "full": "Полные"}
_STATUS = {"active": "Активен", "expired": "Истёк", "revoked": "Отозван"}

def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_expired(expires_at: str, now: datetime | None = None) -> bool:
    try:
        exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return exp <= current


_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS api_access_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL,
    scope TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
)
"""


def format_msk(raw: str) -> str:
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return str(raw or "")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_MSK).strftime("%d.%m.%Y %H:%M")


def token_status(row: dict, now: datetime | None = None) -> str:
    if row.get("revoked_at"):
        return "revoked"
    if is_expired(row.get("expires_at") or "", now):
        return "expired"
    return "active"


def public_token(row: dict, now: datetime | None = None) -> dict:
    status = token_status(row, now)
    scope = row.get("scope") or ""
    prefix = (row.get("token_prefix") or "").strip()
    return {
        "id": row["id"],
        "name": row.get("name") or "",
        "prefix": prefix,
        "scope": scope,
        "scope_label": _SCOPES.get(scope, scope),
        "expires_at": row.get("expires_at") or "",
        "expires_label": format_msk(row.get("expires_at") or ""),
        "status": status,
        "status_label": _STATUS.get(status, status),
    }


async def ensure_api_tokens_table() -> None:
    async with get_db_connection() as db:
        await db.execute(_CREATE_SQL)
        await db.commit()


async def list_api_tokens() -> list[dict]:
    await ensure_api_tokens_table()
    rows = await async_query_db(
        """
        SELECT id, name, token_prefix, scope, expires_at, created_at, revoked_at
        FROM api_access_tokens
        ORDER BY id DESC
        """
    )
    now = datetime.now(timezone.utc)
    return [public_token(row, now) for row in (rows or [])]


def parse_create_payload(data: dict) -> tuple[dict | None, str | None]:
    if not isinstance(data, dict):
        return None, "Некорректные данные"
    name = str(data.get("name") or "").strip()
    if not name or len(name) > 80:
        return None, "Укажите имя токена, до 80 символов"
    if any(ord(ch) < 32 for ch in name):
        return None, "Имя содержит недопустимые символы"
    scope = str(data.get("scope") or "read").strip()
    if scope not in _SCOPES:
        return None, "Права: только чтение или полные"
    days_raw = data.get("days", 30)
    if isinstance(days_raw, bool) or isinstance(days_raw, float):
        return None, "Срок указывается целым числом дней"
    try:
        days = int(str(days_raw).strip())
    except (TypeError, ValueError):
        return None, "Срок указывается целым числом дней"
    if days < 1 or days > 365:
        return None, "Срок от 1 до 365 дней"
    return {"name": name, "scope": scope, "days": days}, None


async def create_api_token(name: str, scope: str, days: int) -> tuple[str, dict]:
    """Возвращает секрет один раз и публичную карточку. Секрет в базу не пишется."""
    await ensure_api_tokens_table()
    raw = "rm_" + secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    created_at = now.isoformat()
    expires_at = (now + timedelta(days=days)).isoformat()
    prefix = raw[:12]
    await async_execute_db(
        """
        INSERT INTO api_access_tokens
            (name, token_hash, token_prefix, scope, expires_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (name, hash_token(raw), prefix, scope, expires_at, created_at),
    )
    row = await async_query_db(
        """
        SELECT id, name, token_prefix, scope, expires_at, created_at, revoked_at
        FROM api_access_tokens
        WHERE token_hash = ?
        """,
        (hash_token(raw),),
        one=True,
    )
    return raw, public_token(row or {
        "id": 0,
        "name": name,
        "token_prefix": prefix,
        "scope": scope,
        "expires_at": expires_at,
        "revoked_at": None,
    }, now)


async def revoke_api_token(token_id: int) -> dict | None:
    await ensure_api_tokens_table()
    now = datetime.now(timezone.utc).isoformat()
    await async_execute_db(
        """
        UPDATE api_access_tokens
        SET revoked_at = ?
        WHERE id = ? AND revoked_at IS NULL
        """,
        (now, token_id),
    )
    row = await async_query_db(
        """
        SELECT id, name, token_prefix, scope, expires_at, created_at, revoked_at
        FROM api_access_tokens
        WHERE id = ?
        """,
        (token_id,),
        one=True,
    )
    if not row:
        return None
    return public_token(row)
