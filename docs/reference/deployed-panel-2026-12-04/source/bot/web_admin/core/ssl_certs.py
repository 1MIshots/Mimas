"""Срок действия TLS-сертификата для доменов из настроек админки."""
from __future__ import annotations

import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from cryptography import x509

MSK = timezone(timedelta(hours=3))
WARN_DAYS = 30

TARGETS = (
    ('rm', 'Домен RM-Only', 'connect_page_url'),
    ('sub', 'Домен SUBPAGE', 'sub_page_url'),
    ('site', 'Домен Веб-Кабинет', 'site_url_page'),
)


def host_port_from_url(url: str) -> tuple[str, int] | None:
    raw = (url or '').strip()
    if not raw:
        return None
    if '://' not in raw:
        raw = 'https://' + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host:
        return None
    if host.startswith('[') and host.endswith(']'):
        host = host[1:-1]
    try:
        host = host.encode('idna').decode('ascii')
    except Exception:
        pass
    port = parsed.port or 443
    return host, port


def cert_days_left(host: str, port: int = 443, timeout: float = 6.0) -> dict:
    """Возвращает days, дату окончания и текст ошибки. Проверка без verify, чтобы истёкший сертификат тоже читался."""
    try:
        pem = ssl.get_server_certificate((host, port), timeout=timeout)
        cert = x509.load_pem_x509_certificate(pem.encode())
    except Exception:
        return {'days': None, 'expires': None, 'error': 'недоступен'}
    expires = cert.not_valid_after_utc
    days = (expires - datetime.now(timezone.utc)).days
    return {
        'days': days,
        'expires': expires.astimezone(MSK).strftime('%d.%m.%Y'),
        'error': None,
    }


def days_phrase(days: int) -> str:
    n = abs(int(days))
    mod10, mod100 = n % 10, n % 100
    if mod10 == 1 and mod100 != 11:
        word = 'день'
    elif 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        word = 'дня'
    else:
        word = 'дней'
    if days < 0:
        return f'истёк {n} {word} назад'
    if days == 0:
        return 'истекает сегодня'
    return f'осталось {n} {word}'
