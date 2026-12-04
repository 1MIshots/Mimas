"""Пути и загрузка .env для защищённого API."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

_XUIWEB_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = _XUIWEB_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"

load_dotenv(ENV_PATH)


def get_app_secret() -> str:
    return (os.getenv("APP_SECRET") or "").strip()


def get_bot_internal_url() -> str:
    return (os.getenv("BOT_INTERNAL_URL") or "REDACTED_CONFIG_VALUE").strip().rstrip("/")


def read_project_version() -> str:
    """Версия бота из корневого config.APP_VERSION."""
    try:
        root = str(PROJECT_ROOT)
        if root not in sys.path:
            sys.path.insert(0, root)
        from config import APP_VERSION
        return (APP_VERSION or "").strip() or "unknown"
    except Exception:
        return "unknown"
