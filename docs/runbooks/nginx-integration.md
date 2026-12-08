# Nginx перед API интеграции Mimas

[ADR-0026](../adr/0026-access-policies-admin-recovery.md), п. 1–3, 6–7.
Пример рассчитан на Linux, где Nginx и Mimas работают на одной машине.
Публичный HTTPS бота при развёртывании заканчивается на Nginx, а
внутренний HTTP панели слушает loopback. У админки отдельный HTTPS
listener для SSH-туннеля и, если включён, свой прямой HTTPS.

## Настройки панели

Добавьте эти поля в существующий `panel.json`. Сохраните блок `admin`
с настройками туннеля и сертификата. Порты 8080 и 8081 ниже выбраны для
примера.

```json
{
  "listen": "127.0.0.1:8080",
  "trusted_proxies": ["127.0.0.1"],
  "integration": {
    "allowed_ips": ["127.0.0.2"]
  }
}
```

В примере `127.0.0.1` в `trusted_proxies` — адрес Nginx при соединении с
панелью. `127.0.0.2` — адрес клиента бота на loopback для проверки. При
развёртывании укажите реальный исходящий адрес бота, видимый Nginx.
Список доверенных прокси содержит только контролируемые прокси.
У каждого запроса бота остаётся API-токен со scope для нужного маршрута.

## Конфигурация Nginx

Этот блок вставляется в контекст `http`. Он принимает запросы на
`127.0.0.1:8081` и передаёт только API интеграции.

```nginx
server {
    listen 127.0.0.1:8081;
    server_name localhost;

    location ^~ /api/v1/ {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_set_header X-Forwarded-For $remote_addr;
    }

    location / {
        return 404;
    }
}
```

Для рабочего входа бота используйте этот `location` в его HTTPS-блоке.
Путь к административному listener через Nginx не прокладывается.
Проверки `/readyz` и `/healthz` выполняются локально на `listen` панели.

`$remote_addr` в этой схеме — адрес соединения с Nginx. Директива заменяет
входящее значение `X-Forwarded-For`, так что адрес подтверждает сам прокси.
Пересылка входящего значения без этой привязки оставляет источник адреса
непроверенным. Если в Nginx глобально настроен `realip`, проверьте, что
он принимает адреса только от прокси, которым вы доверяете. [Директива
proxy_set_header](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header) ·
[Модуль realip](https://nginx.org/en/docs/http/ngx_http_realip_module.html)

В цепочке контролируемых прокси внешний прокси выставляет адрес клиента,
а внутренние могут дополнять цепочку через `$proxy_add_x_forwarded_for`.
Укажите адреса этих прокси в `trusted_proxies`. Mimas идёт от правого
края и использует первый адрес вне списка. [Переменная
proxy_add_x_forwarded_for](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#var_proxy_add_x_forwarded_for)

## Проверка на loopback

Проверьте синтаксис через `nginx -t`. После загрузки тестового файла и
запуска панели проверьте обычный запрос с разрешённого локального адреса.

```sh
curl --noproxy '*' --interface 127.0.0.2 -sS -o /dev/null \
    -w '%{http_code}\n' http://127.0.0.1:8081/api/v1/entitlements
```

| Запрос | Ожидается |
|---|---|
| С разрешённого адреса с токеном `entitlements:read` | `200` и список прав интеграции |
| С разрешённого адреса без токена | `401 unauthenticated` |
| С другого адреса | `403 address_not_allowed` |
| От доверенного прокси без адреса клиента | `400 forwarded_for_invalid` |

[Результат проверки с Nginx на тестовом VPS](../../panel/CLIENT-ADDRESS-REPORT.md#проверка-с-настоящим-nginx).
