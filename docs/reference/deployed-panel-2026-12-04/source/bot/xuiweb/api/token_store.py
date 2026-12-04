"""Поиск выпущенных в админке токенов xuiweb/api. В базе только SHA-256."""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from datetime import datetime, timezone

import aiosqlite

from .config import PROJECT_ROOT

logger = logging.getLogger(__name__)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def db_path() -> str:
    return str(PROJECT_ROOT / "vpn_bot.db")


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


async def lookup_token_scope(raw: str, path: str | None = None) -> str | None:
    """'read' или 'full', если токен есть, не отозван и не истёк."""
    token = (raw or "").strip()
    if not token or len(token) > 512:
        return None
    file_path = path or db_path()
    if not os.path.exists(file_path):
        return None
    try:
        conn = await aiosqlite.connect(f"file:{file_path}?mode=ro", uri=True, timeout=5)
    except Exception as exc:
        logger.warning("[api-token] db open failed: %s", type(exc).__name__)
        return None
    try:
        await conn.execute("PRAGMA busy_timeout=5000;")
        cursor = await conn.execute(
            """
            SELECT scope, expires_at, revoked_at
            FROM api_access_tokens
            WHERE token_hash = ?
            """,
            (hash_token(token),),
        )
        row = await cursor.fetchone()
    except sqlite3.OperationalError:
        return None
    except Exception as exc:
        logger.warning("[api-token] lookup failed: %s", type(exc).__name__)
        return None
    finally:
        await conn.close()
    if not row:
        return None
    scope, expires_at, revoked_at = row[0], row[1], row[2]
    if revoked_at:
        return None
    if scope not in ("read", "full"):
        return None
    if is_expired(expires_at):
        return None
    return scope


def scope_allows(scope: str | None, method: str) -> bool:
    if scope == "full":
        return True
    if scope == "read":
        return (method or "").upper() in _READ_METHODS
    return False
