"""Причины блокировки. Список совпадает с модалкой клиента в админке."""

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
    """Готовый пункт модалки, свой текст или произвольная строка reason."""
    p = (preset or '').strip()
    c = (custom or '').strip()
    if p and p != CUSTOM_REASON_KEY and p in BLOCK_REASON_PRESETS:
        return p
    if p == CUSTOM_REASON_KEY:
        return c[:REASON_MAX_LEN]
    if c:
        return c[:REASON_MAX_LEN]
    if p:
        return p[:REASON_MAX_LEN]
    return ''
