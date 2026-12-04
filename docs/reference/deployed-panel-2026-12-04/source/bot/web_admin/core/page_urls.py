"""Публичные URL бота и сайта из settings (bot_url_page / site_url_page)."""


def normalize_page_url(value: str | None) -> str:
    return (value or '').strip().rstrip('/')


async def load_runtime_page_urls() -> tuple[str, str]:
    from web_admin.async_db import async_query_db

    rows = await async_query_db(
        "SELECT key, value FROM settings WHERE key IN ('bot_url_page', 'site_url_page')",
    ) or []
    mapped = {r['key']: normalize_page_url(r.get('value')) for r in rows}
    return mapped.get('bot_url_page', ''), mapped.get('site_url_page', '')
