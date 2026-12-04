"""Описание API чекера аутбаундов (checker/install.sh) для страницы «Инструменты → API»."""
from __future__ import annotations

INSTALL_URL = 'https://update.3xstore.org/checker/install.sh'

INTRO = {
    'install': f'curl -fsSL {INSTALL_URL} -o install.sh && bash install.sh',
    'base': 'https://<домен чекера>:<порт>',
    'auth': 'Authorization: Bearer <API-ключ>   (или заголовок X-Api-Key: <API-ключ>)',
}

_OUTBOUND = '''{
  "tag": "nl-vless",
  "protocol": "vless",
  "settings": {"vnext": [{"address": "nl.example.com", "port": 443,
    "users": [{"id": "UUID", "encryption": "none", "flow": "xtls-rprx-vision"}]}]},
  "streamSettings": {"network": "tcp", "security": "reality",
    "realitySettings": {"serverName": "www.microsoft.com", "publicKey": "...", "shortId": "..."}}
}'''

ENDPOINTS = [
    {
        'method': 'GET',
        'path': '/api/health',
        'summary': 'Связь с чекером: версия, Xray, IP и страна сервера',
        'about': (
            'Проверка, что чекер жив и ключ подходит. Возвращает версию чекера, версию Xray и внешний IP '
            'сервера с кодом страны (по cloudflare.com/cdn-cgi/trace). IP и страна кэшируются на 10 минут.\n'
            'Этот же запрос делает кнопка «Связь» в системных настройках.'
        ),
        'python': '''import httpx

CHECKER = "https://check-nl.example.com:8443"
KEY = "chk_..."

r = httpx.get(f"{CHECKER}/api/health",
              headers={"Authorization": f"Bearer {KEY}"}, timeout=10)
print(r.json())''',
        'curl': '''curl -s https://check-nl.example.com:8443/api/health \\
  -H "Authorization: Bearer chk_..."''',
        'responses': '''{
  "ok": true,
  "version": "1.0.0",
  "xray": "Xray 26.11.9 (Xray, Penetrates Everything.) 676eaf6 (go1.27.3 linux/amd64)",
  "ip": "203.0.113.10",
  "loc": "NL",
  "colo": "AMS"
}''',
        'errors': (
            '401 {"ok": false, "error": "Неверный API-ключ"}\n'
            '429 {"ok": false, "error": "Слишком много неверных попыток, подождите"} — 10 неверных ключей '
            'с одного IP блокируют его на 10 минут'
        ),
    },
    {
        'method': 'POST',
        'path': '/api/check',
        'summary': 'Проверка аутбаундов Xray через временный Xray на чекере',
        'about': (
            'Принимает до 40 аутбаундов в формате Xray (как в config-профиле Remnawave). Чекер поднимает '
            'один временный Xray, на каждый аутбаунд — свой локальный HTTP-вход, и через каждый делает запрос '
            'к https://www.cloudflare.com/cdn-cgi/trace (таймаут 10 с). Задержка — время второго запроса, '
            'first_ms — первого, вместе с установкой соединения.\n\n'
            'Поля запроса:\n'
            '  outbounds — массив аутбаундов (обязательно)\n'
            '  via — необязательный прокси-аутбаунд (VLESS, Trojan, Shadowsocks…), поверх которого '
            'пускается WireGuard (dialerProxy). Нужен, если UDP WireGuard с чекера режется\n\n'
            'Что меняется перед проверкой: убираются proxySettings, sendThrough и sockopt.dialerProxy, '
            'interface, mark, tproxy; у WireGuard включается noKernelTun. freedom, blackhole, dns и loopback '
            'не проверяются (ok: null, skipped: true).\n'
            'Если один аутбаунд не даёт Xray запуститься, остальные перепроверяются по одному, а у '
            'битого в error будет текст ошибки Xray. Проверки на одном чекере идут по очереди.\n'
            'Адрес проверки зашит в чекере и в запросе не передаётся.'
        ),
        'python': f'''import httpx

CHECKER = "https://check-nl.example.com:8443"
KEY = "chk_..."

outbound = {_OUTBOUND}

r = httpx.post(f"{{CHECKER}}/api/check",
               headers={{"Authorization": f"Bearer {{KEY}}"}},
               json={{"outbounds": [outbound]}}, timeout=150)
for item in r.json()["results"]:
    print(item["tag"], item.get("ok"), item.get("latency_ms"), item.get("error"))''',
        'curl': '''curl -s https://check-nl.example.com:8443/api/check \\
  -H "Authorization: Bearer chk_..." \\
  -H "Content-Type: application/json" \\
  -d '{"outbounds": [{"tag": "warp", "protocol": "wireguard", "settings": {
        "secretKey": "...", "address": ["172.16.0.2/32"],
        "peers": [{"publicKey": "REDACTED_SECRET_VALUE=",
                   "endpoint": "engage.cloudflareclient.com:2408"}],
        "reserved": [0, 0, 0]}}]}\'''',
        'responses': '''{
  "ok": true,
  "checker": "1.0.0",
  "results": [
    {"tag": "nl-vless", "ok": true, "latency_ms": 41, "first_ms": 212,
     "ip": "203.0.113.10", "loc": "NL", "colo": "AMS", "warp": "off"},
    {"tag": "warp", "ok": false, "error": "WireGuard не ответил",
     "hint": "С чекера не прошло рукопожатие с engage.cloudflareclient.com:2408. ..."},
    {"tag": "DIRECT", "ok": null, "skipped": true, "error": "Не прокси — проверять нечего"}
  ]
}

Поля результата: tag, ok (true / false / null), latency_ms, first_ms, ip, loc, colo,
warp (on / plus / off — для WARP), error, hint (подсказка), note (например «Проверено через …»).''',
        'errors': (
            '400 {"ok": false, "error": "Нет аутбаундов для проверки"}\n'
            '400 {"ok": false, "error": "Не больше 40 аутбаундов за раз"}\n'
            '400 {"ok": false, "error": "«WG через» должен быть прокси-аутбаундом (VLESS, Trojan, Shadowsocks…)"}\n'
            '400 {"ok": false, "error": "Тело запроса — не JSON"}\n'
            '401 / 429 — как у /api/health\n'
            '500 {"ok": false, "error": "Ошибка проверки на чекере"}\n'
            'Ошибка конкретного аутбаунда — не HTTP-ошибка: ответ 200, а в results у него ok: false и error.'
        ),
    },
]
