"""Настройки runtime-проверки абуза триала по HWID (HWID Control)."""
from __future__ import annotations

from typing import Any, Dict

from app_config import app_conf

try:
    from xuiweb.abuse.trial_hwid import (
        DEFAULT_THRESHOLD,
        DEFAULT_TRIAL_DAYS,
        MAX_THRESHOLD,
        MIN_THRESHOLD,
        SETTING_ENABLED,
        SETTING_THRESHOLD,
        SETTING_TRIAL_DAYS,
        parse_enabled,
        parse_threshold,
        parse_trial_days,
        window_days,
    )
except ImportError:
    from abuse.trial_hwid import (  # type: ignore[no-redef]
        DEFAULT_THRESHOLD,
        DEFAULT_TRIAL_DAYS,
        MAX_THRESHOLD,
        MIN_THRESHOLD,
        SETTING_ENABLED,
        SETTING_THRESHOLD,
        SETTING_TRIAL_DAYS,
        parse_enabled,
        parse_threshold,
        parse_trial_days,
        window_days,
    )


async def ensure_trial_hwid_abuse_settings() -> None:
    from web_admin.async_db import async_execute_db

    defaults = [
        (SETTING_ENABLED, '0',
         'Абуз триала по HWID: runtime-проверка в xuiweb без записи в blocklist (0/1)'),
        (SETTING_THRESHOLD, str(DEFAULT_THRESHOLD),
         'Абуз триала по HWID: мин. число неоплаченных аккаунтов на одном HWID (от 2)'),
    ]
    for key, value, desc in defaults:
        await async_execute_db(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            (key, value, desc),
        )


async def load_trial_hwid_abuse_settings() -> Dict[str, Any]:
    await app_conf.load_settings()
    await ensure_trial_hwid_abuse_settings()
    await app_conf.load_settings()

    trial_days = parse_trial_days(app_conf.get(SETTING_TRIAL_DAYS, DEFAULT_TRIAL_DAYS), DEFAULT_TRIAL_DAYS)
    return {
        'enabled': parse_enabled(app_conf.get(SETTING_ENABLED, '0')),
        'threshold': parse_threshold(app_conf.get(SETTING_THRESHOLD, DEFAULT_THRESHOLD), DEFAULT_THRESHOLD),
        'trial_days': trial_days,
        'window_days': window_days(trial_days),
        'min_threshold': MIN_THRESHOLD,
        'max_threshold': MAX_THRESHOLD,
    }


async def save_trial_hwid_abuse_settings(*, enabled: bool, threshold: int) -> Dict[str, Any]:
    from web_admin.async_db import async_execute_db

    await ensure_trial_hwid_abuse_settings()
    threshold = parse_threshold(threshold, DEFAULT_THRESHOLD)
    updates = (
        (SETTING_ENABLED, '1' if enabled else '0'),
        (SETTING_THRESHOLD, str(threshold)),
    )
    for key, val in updates:
        await async_execute_db('UPDATE settings SET value = ? WHERE key = ?', (val, key))
    await app_conf.load_settings()
    return await load_trial_hwid_abuse_settings()


async def list_trial_hwid_abuse_journal(*, search: str = '', limit: int = 80) -> Dict[str, Any]:
    try:
        from xuiweb.abuse.journal import list_trial_hwid_abuse_log
    except ImportError:
        from abuse.journal import list_trial_hwid_abuse_log  # type: ignore[no-redef]
    return await list_trial_hwid_abuse_log(search=search, limit=limit)


async def purge_trial_hwid_abuse_journal() -> int:
    try:
        from xuiweb.abuse.journal import purge_trial_hwid_abuse_log
    except ImportError:
        from abuse.journal import purge_trial_hwid_abuse_log  # type: ignore[no-redef]
    return await purge_trial_hwid_abuse_log()
