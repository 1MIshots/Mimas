"""Причины блокировки клиента (users.reason_block)."""

from __future__ import annotations

BLOCK_REASON_PRESETS: tuple[str, ...] = (
    'Совершение DDoS-атак',
    'Угрозы проведения DDoS-атак',
    'Вымогательство в любом виде',
    'Шаринг подписок',
    'Перепродажа подписок.',
    'Абуз пробного периода',
    'Абуз трафика',
    'Скам',
    'Запрос абузерских чарджбеков',
    'Переманивание пользователей любым видом',
    'Рекламные предложения',
    'Вредительские действия',
    'Нарушение IP Control',
    'Нарушение HWID',
)

CUSTOM_REASON_KEY = '__custom__'
REASON_MAX_LEN = 200


def normalize_block_reason(preset: str | None, custom: str | None = None) -> str:
    """Готовый пункт или свой текст. Пусто — без причины."""
    p = (preset or '').strip()
    c = (custom or '').strip()
    if p and p != CUSTOM_REASON_KEY and p in BLOCK_REASON_PRESETS:
        return p
    text = c if (p == CUSTOM_REASON_KEY or p not in BLOCK_REASON_PRESETS) else p
    return text[:REASON_MAX_LEN]


async def ensure_reason_block_column() -> None:
    from web_admin.async_db import (
        async_execute_db,
        get_table_columns_cached,
        invalidate_table_columns_cache,
    )

    cols = await get_table_columns_cached('users')
    if 'reason_block' in cols:
        return
    try:
        await async_execute_db('ALTER TABLE users ADD COLUMN reason_block TEXT', ())
    except Exception:
        pass
    invalidate_table_columns_cache('users')
