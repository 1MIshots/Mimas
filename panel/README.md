# Mimas Panel (Foundation A1)

Шаг 1 A2: для запуска `serve` обязателен `kek_file` — путь к приватному
бинарному файлу из 32 байт. Создание: `mimas-panel init-keys -out <новый файл>`.
Ротации и переход существующей установки описаны в
[инструкции ключей](../docs/runbooks/encryption-keys.md); проверки —
[KEYS-REPORT.md](KEYS-REPORT.md). Миграции применяются отдельно от запуска.

Шаги 1–4 плана [a1-first-slice.md](../docs/plan/a1-first-slice.md): настройки,
проверка PostgreSQL 18, схема и миграции, HTTP-сервер с `/healthz` и `/readyz`,
вход администратора, сессии и API-токены (ADR-0017), права от внешней
панели (ADR-0018). Это ещё не рабочая панель: доставки доступов пока нет.

Веб-интерфейс (шаг 6а A2, ADR-0022) отдаёт только административный адрес
(`https://admin.<домен>:8443`, блок `admin`): GET и HEAD вне `/api/`.
Обычная сборка встраивает заглушку «Веб-интерфейс не собран»; настоящий UI —
после `npm run build` в `web/` и сборки с тегом `webui`:

```sh
bash web/check.sh                                   # проверки и сборка UI
go build -tags webui -o mimas-panel ./panel/cmd/mimas-panel
```

Подробно — [`web/README.md`](../web/README.md), проверки —
[UI-REPORT.md](UI-REPORT.md).

## Настройки

`/etc/mimas/panel.json` (принимается только этот набор полей):

```json
{
  "listen": "127.0.0.1:8080",
  "database_url_file": "/etc/mimas/database-url",
  "migrate_database_url_file": "/etc/mimas/migrate-database-url",
  "authorization_lease_ttl": "<значение после измерений восстановления>",
  "recovery_public_key_file": "/etc/mimas/recovery.pub",
  "audit_retention_days": 365,
  "max_connections": 512,
  "admin": {
    "hostname": "admin.example.com",
    "tunnel_listen": "127.0.0.1:8443",
    "tls_cert_file": "/etc/mimas/admin.crt",
    "tls_key_file": "/etc/mimas/admin.key"
  },
  "trusted_proxies": ["127.0.0.1"],
  "integration": {
    "allowed_ips": ["203.0.113.7"]
  },
  "shutdown_timeout": "10s"
}
```

- `recovery_public_key_file` обязателен для `serve` (ADR-0024, решение
  В9-1-а). Это публичный ключ восстановления из `mimas-recovery keygen`;
  файл не должен быть доступен на запись группе и другим. Каждая нода
  получает ключ при регистрации. Инструкция —
  [`docs/runbooks/recovery-key.md`](../docs/runbooks/recovery-key.md).
- `authorization_lease_ttl` обязателен и не имеет значения по умолчанию:
  значение для выпуска выбирается после измерений M1–M7 (ADR-0013).
  Допустимо от `1m` до `168h`.
- Две строки подключения к БД (ADR-0025), каждая в своём файле одной
  строкой с правами `600`; в JSON, переменных окружения и логах их нет:
  - `database_url_file` — роль `mimas_app`, под ней работают `serve` и
    `setup-token`;
  - `migrate_database_url_file` — владелец схемы `mimas_owner`, его читает
    только `migrate`. `serve` этот файл не открывает.
  `serve` не запускается под владельцем, суперпользователем или другой
  слишком сильной ролью. Создание ролей и перевод установки A1 —
  [`docs/runbooks/database-roles.md`](../docs/runbooks/database-roles.md).
- `audit_retention_days` — срок хранения журнала аудита, по умолчанию 365,
  от 90 до 3650 (ADR-0025). Старые записи раз в час удаляет функция
  владельца `mimas.audit_purge`, каждый раз оставляя запись `audit.purge`.
  Неудачные входы под несуществующими именами записываются не по одному, а
  одной записью `login.failed.unknown` за 15 минут; имени нет ни в журнале,
  ни в счётчике окон. Счётчик блокировки перебора (ADR-0017) хранит не
  имя, а его HMAC-SHA-256 под ключом `login-throttle` (ADR-0028).
- `web_origins` — только без блока `admin` (режим A1): точные адреса
  админки в браузере (`https://имя` или `https://имя:порт`, строчными
  буквами, без пути и без `:443`; ADR-0023).
  Только с ними работает вход через cookie; запрос с cookie на другой адрес
  (`Host`) или со страницы другого адреса (`Origin`) отклоняется. Без поля
  вход через браузер выключен, Bearer-сессии и API-токены работают.
- `listen` — явный адрес и порт. Наружу панель выходит через Nginx.
- `trusted_proxies` — адреса или префиксы CIDR прокси перед `listen`
  (обычно Nginx на той же машине: `127.0.0.1`), до 64 записей. Только от
  них читается `X-Forwarded-For`, справа налево: клиент — первый справа
  адрес не из списка. От остальных заголовок не читается. Запрос от
  прокси без заголовка, с испорченным заголовком или только с адресами
  прокси в нём — 400
  `forwarded_for_invalid`. В Nginx: `proxy_set_header X-Forwarded-For
  $proxy_add_x_forwarded_for;` (или `$remote_addr`). По умолчанию пусто
  (шаг 10в-2).
- `integration.allowed_ips` — адреса панели бота, до 64 записей (адреса
  или префиксы CIDR). Запрос к `listen` с другого адреса получает 403
  `address_not_allowed` до проверки токена. Пустой список — адрес не
  ограничен (токен нужен всегда), в журнале предупреждение. Блок
  `integration` задаётся только вместе с блоком `admin`. Отчёт —
  [`CLIENT-ADDRESS-REPORT.md`](CLIENT-ADDRESS-REPORT.md).
- `admin` — отдельный вход администратора (ADR-0026, шаг 10б). Если блок
  есть, вход, UI и API администратора работают только на `tunnel_listen`
  по HTTPS, а на `listen` остаются API бота (`/api/v1/entitlements…`,
  `whoami`, `users` по API-токену), `/healthz` и `/readyz`.
  - `hostname` — имя админки строчными буквами;
  - `tunnel_listen` — только loopback-IP с портом, вход через SSH-туннель;
  - `tls_cert_file` и `tls_key_file` — сертификат на это имя и ключ с
    правами `600`; обновлённый сертификат панель подхватывает сама, без
    перезапуска;
  - `max_connections` — по умолчанию 64 на каждый административный
    listener;
  - `https_listen` и `allowed_ips` — необязательный прямой HTTPS-вход
    (шаг 10в-1). `https_listen` — внешний адрес с портом, `allowed_ips` —
    обязательный список от 1 до 64 адресов или префиксов CIDR. Соединение
    с другого адреса закрывается сразу, до TLS. Адрес в браузере —
    `https://<hostname>` (или с портом, если не 443). Предел
    `max_connections_per_address` (по умолчанию 16) действует только
    здесь. Отчёт — [`DIRECT-ADMIN-REPORT.md`](DIRECT-ADMIN-REPORT.md).
  Адрес в браузере — `https://<hostname>:<порт tunnel_listen>`. Запрос с
  другим `Host` получает 403 до проверки пароля. С блоком `admin` поле
  `web_origins` не задаётся. Без блока всё работает как в A1, на `listen`,
  с предупреждением в журнале. Отчёт —
  [`ADMIN-LISTENER-REPORT.md`](ADMIN-LISTENER-REPORT.md).
- `max_connections` — сколько соединений `listen` держит одновременно, по
  умолчанию 512, от 16 до 65536; лишние закрываются сразу (ADR-0026 п. 12,
  защита памяти от потока запросов). `max_connections_per_address` —
  предел на один IP-адрес, по умолчанию 0 (выключен: за Nginx у всех
  соединений адрес Nginx). Такие же поля есть в блоке `control`, там по
  умолчанию 1024. О сброшенных соединениях журнал пишет не чаще раза в
  минуту. Замер — [`FLOOD-REPORT.md`](FLOOD-REPORT.md).
- `rate_limits.login_per_minute` — сколько попыток входа в минуту
  принимается с одного адреса клиента: установка, восстановление доступа,
  вход, код TOTP и подтверждение опасной операции. По умолчанию 10, от 1 до 600. Сверх
  предела — 429 `rate_limited` с `Retry-After`, до проверки пароля: счётчик
  блокировки по имени не растёт. У каждого listener свой счёт; IPv6
  считается по сети /64. Отчёт — [`LOGIN-RATE-REPORT.md`](LOGIN-RATE-REPORT.md).
- `rate_limits.integration_token_per_minute` (по умолчанию 3000) и
  `rate_limits.integration_address_per_minute` (по умолчанию 6000), оба
  от 1 до 600000 — сколько запросов в минуту `listen` принимает на один
  API-токен и с одного адреса клиента. Адрес считается до поиска токена,
  токен — сразу после. Сверх предела — 429 `rate_limited` с
  `Retry-After`. За Nginx без `trusted_proxies` все клиенты — один адрес.
  Отчёт — [`BOT-RATE-REPORT.md`](BOT-RATE-REPORT.md).

## Резервные копии (A2, шаг 7)

`mimas-panel backup -config …` создаёт зашифрованный age-архив БД, KEK,
CA и манифеста для минимум двух разных публичных X25519-получателей.
Команда использует подключение владельца схемы, существующий файл не
перезаписывает. `verify-backup` выполняется вне панели с приватным ключом
хранителя и доверенным внешним SHA-256, без конфигурации и PostgreSQL.
`rehearse-backup` применяет копию в отдельном временном кластере PostgreSQL
18 и сверяет данные и ключи. Для обоих режимов используется один доверенный
SHA-256 зашифрованного файла. `restore -config … -in … -identity-file …
-sha256 …` восстанавливает копию в пустую базу на чистом хосте, создаёт
файлы KEK и CA из копии (только новые) и оставляет панель в режиме
восстановления (ADR-0024, шаг 8б,
[отчёт](RESTORE-REPORT.md)). Команды, не завершённые в копии, становятся
`needs_check` с `restore_id` и снова не отправляются.

Настройки, права файлов, команды и пример ежедневного timer —
[`docs/runbooks/backups.md`](../docs/runbooks/backups.md); проверки и
ограничения — [`BACKUP-REPORT.md`](BACKUP-REPORT.md).

Повысить эпоху после restore может только администратор, подписав
`EpochAdvance` офлайн-ключом. Для этого есть отдельная программа
`mimas-recovery` (`panel/cmd/mimas-recovery`, ADR-0024 п. 4). Она не
запускается на сервере панели:

- `keygen` создаёт ключ в файле под паролем (age, scrypt);
- `sign` подписывает повышение для одного восстановления, срок — до
  24 часов;
- `verify` проверяет подписанный файл.

Формат — пакет `internal/epochadvance`. Подписанный файл загружает
Administrator с повторным подтверждением:
`POST /api/v1/recovery-mode/epoch-advance` с телом
`{"epoch_advance": "<текст файла>"}`. Панель проверяет подпись, а функция
базы — восстановление и эпохи. После этого режим переходит в фазу 2
([отчёт](EPOCH-UPLOAD-REPORT.md)). В фазе 2 нода на старой эпохе
получает принятый файл вместе с отказом `epoch_behind` (поле
`epoch_advance` в `hello` и опросе, строка `epoch_advance` в потоке),
проверяет его ключом, закреплённым при регистрации, и снова присылает
`hello` на новой эпохе ([отчёт](EPOCH-DELIVERY-REPORT.md)).

В режиме восстановления ноды присылают в `hello` свидетельства: номер
последней команды, учёт, версию Access State. Панель хранит наибольшие
значения за текущий restore. `GET /api/v1/recovery-mode` показывает их в
поле `evidence` вместе с максимумом известных эпох: новая эпоха должна
быть выше него ([отчёт](NODE-EVIDENCE-REPORT.md)). Подробности —
[отчёт](EPOCH-ADVANCE-REPORT.md).

## Развёртывание схемы

Миграции **не применяются при старте** (ADR-0002). Порядок: бэкап → проверка
на копии → `migrate` → запуск.

```sh
mimas-panel migrate -config /etc/mimas/panel.json   # «applied migrations [1] …» или «schema is up to date …»
mimas-panel -config /etc/mimas/panel.json           # serve
```

`serve` отказывается работать, если версия схемы в БД не совпадает с той,
для которой собрана панель (старше или новее). Одновременные `migrate`
сериализуются блокировкой PostgreSQL. В рабочей среде миграции только
вперёд. Схема v1 (`panel/migrations/00001_identity.sql`): `mimas.users`,
`mimas.entitlements`, `mimas.subscriptions`. Подписка может ссылаться только
на право **того же** пользователя (составной внешний ключ). Удаление права
с подписками и пользователя с правами запрещено.

## Первый администратор и вход (ADR-0017)

1. На сервере панели создайте одноразовый токен установки. Он записывается
   **в новый файл** с правами `600` и на экран не выводится; действует 1 час
   (`-ttl`, не больше `24h`) и только один раз:

   ```sh
   mimas-panel setup-token -config /etc/mimas/panel.json -out /root/mimas-setup-token
   ```

   Если файл уже есть, команда откажет — удалите старый файл. Если
   администратор уже создан, команда тоже откажет.
2. Создайте администратора. Пароль — от 15 символов, без `"` и `\`
   (так его проще передать из оболочки). `read -s` не показывает пароль и не
   сохраняет его в истории команд; `printf` встроен в bash, поэтому пароль не
   виден в списке процессов:

   ```sh
   read -rs -p 'Пароль администратора: ' MIMAS_PW; echo
   printf '{"setup_token":"%s","username":"admin","password":"%s"}' "$(cat /root/mimas-setup-token)" "$MIMAS_PW" \
     | curl -sS -X POST --resolve admin.example.com:8443:127.0.0.1 \
         https://admin.example.com:8443/api/v1/setup -H 'Content-Type: application/json' --data-binary @-
   unset MIMAS_PW; rm /root/mimas-setup-token
   ```

   При блоке `admin` установка принимается только на административном
   адресе: на `listen` её нет (404). Команда выше выполняется на сервере:
   `--resolve` направляет имя админки на `127.0.0.1`, а сертификат
   проверяется по этому имени (замените имя и порт на `admin.hostname` и
   порт `tunnel_listen`). Без блока `admin` (режим A1) адрес —
   `http://127.0.0.1:8080/api/v1/setup` (ваш `listen`), без `--resolve`.

   Второй раз создать «первого» администратора нельзя: БД хранит не больше
   одной записи о завершённой установке.

### Роли и учётные записи (ADR-0023)

Роли: **Administrator**, **Operator**, **Read-only**. Первый администратор —
Administrator. Права проверяет сервер по одной таблице маршрутов
(`internal/api/routes.go`): Operator управляет нодами и командами, но не
учётными записями, API-токенами и ручным закрытием `needs_check`;
Read-only только читает. Последнего действующего Administrator нельзя
понизить или отключить. Смена роли и отключение сразу закрывают все
сессии учётной записи.

**Опасные операции** — учётные записи, выпуск и отзыв API-токенов, ручное
закрытие `needs_check`, новые коды восстановления — требуют подтверждения
кодом TOTP: `POST /api/v1/sessions/current/confirmation {"code"}`.
Подтверждение действует 5 минут и только для этой сессии; без него —
403 `confirmation_required`.

### TOTP (ADR-0023, шаг 4 A2)

TOTP обязателен для всех ролей. Подойдёт любое приложение-аутентификатор
(RFC 6238: SHA-1, 30 секунд, 6 цифр).

1. **Вход паролем** (`POST /api/v1/sessions`) даёт только ограниченную
   сессию — поле `stage` в ответе:
   - `enrollment` (15 минут) — у учётной записи ещё нет TOTP; можно только
     включить его;
   - `second_factor` (5 минут) — TOTP есть; можно только ввести код.
2. **Включение.** `POST /api/v1/me/totp/enrollment` один раз показывает
   `secret` (ключ для ручного ввода) и `otpauth_uri` (ссылка для приложения;
   QR-кода в этой версии нет). Seed хранится только зашифрованным
   (DEK `totp-seed`). `POST /api/v1/me/totp/enrollment/confirm {"code"}`
   включает TOTP по первому верному коду и один раз показывает 10 кодов
   восстановления. Ограниченная сессия при этом заменяется полной;
   остальные сессии учётной записи закрываются.
3. **Код при входе.** `POST /api/v1/sessions/current/second-factor
   {"code"}` выдаёт полную сессию (12 часов). Каждый код принимается один
   раз; два одновременных запроса с одним кодом не проходят оба.
4. **Код восстановления** вместо кода TOTP —
   `{"recovery_code":"xxxx-xxxx-xxxx-xxxx"}`. Каждый код работает один раз
   и даёт сессию `recovery`: в ней можно только завести новый seed (шаг 2).
5. Неверные коды считаются вместе с неверными паролями: 5 неудач за
   15 минут закрывают вход под именем. Верный пароль учётной записи с TOTP
   счётчик не сбрасывает — только верный код.

Из браузера каждый шаг — изменяющий запрос с cookie, поэтому нужны
`X-Mimas-CSRF` и `Origin`, как везде. После шага 3 или подтверждения
включения ставится **новая** cookie, а в ответе — новый `csrf_token`;
старая cookie больше не принимается.

**Обновление с версии до шага 4.** Миграция 21 закрывает все действующие
сессии: они выданы без второго фактора. Учётные записи и API-токены
остаются. Каждый администратор (и скрипт, который входит паролем) входит
заново и включает TOTP.

Для перехода со схемы 20 остановите прежнюю панель и создайте копию её
сборкой. Этой же сборкой выполните `rehearse-backup` вне панели: нужна
версия, которая знает схему 20. Затем примените `migrate` новой сборкой,
запустите её и войдите с прежним паролем, чтобы включить TOTP. Сохраните
показанные коды восстановления. [Команды для копии и репетиции](../docs/runbooks/backups.md).

### Восстановление доступа (ADR-0026 п. 8–9, шаг 10г A2)

Если администратор потерял пароль или телефон с TOTP (и коды
восстановления), доступ возвращают с сервера панели:

1. На сервере создайте одноразовый токен восстановления для учётной
   записи. Как и токен установки, он пишется **в новый файл** с правами
   `600`, на экран не выводится, действует 1 час (`-ttl`, не больше `24h`)
   и один раз:

   ```sh
   mimas-panel recovery-token -config /etc/mimas/panel.json -account admin -out /root/mimas-recovery-token
   ```

   Для неизвестной или отключённой учётной записи команда откажет:
   отключение — решение администратора, а не потерянный пароль.
2. Задайте новый пароль запросом `POST /api/v1/recovery
   {"recovery_token","password"}` на административном адресе (туннель или
   прямой HTTPS). На `listen` этого маршрута нет никогда: в режиме A1 (без
   блока `admin`) `listen` смотрит в интернет, поэтому для восстановления
   сначала добавьте блок `admin` (вход через SSH-туннель,
   [инструкция](../docs/runbooks/admin-access.md)). Пароль передаётся так
   же, как при установке (`read -s`, `printf`), затем файл токена
   удаляется.
3. После этого: пароль заменён, TOTP и коды восстановления удалены, все
   сессии учётной записи закрыты, блокировка входа под этим именем снята.
   Следующий вход — новым паролем, и TOTP включается заново. В аудите —
   события `recovery_token.create` и `admin.recover` с автором `host`.

Токен работает один раз: два одновременных запроса с ним не проходят оба.
Попытки восстановления считаются в `rate_limits.login_per_minute` вместе со
входом. Восстановление попадает в «Требует внимания» (ниже) и остаётся там,
пока Administrator не отметит, что видел.

### Требует внимания (ТЗ §10.1, шаг 10г-2 A2)

Каталог событий, которые должен увидеть человек; блок «Требует внимания»
на Дашборде будет читать его (UI — шаг 6). Одна запись на код и ресурс:
повтор увеличивает `occurrences`, обновляет `last_seen_at` и снова
открывает запись, даже если её уже отметили. У записи — код, важность
(`info`, `warning`, `critical`), ресурс, первое и последнее появление,
состояние (`open`, `acknowledged`) и текст с подсказкой по-русски и
по-английски. Секретов в записи нет.

Сейчас код один — `admin.recovered` (`critical`): доступ учётной записи
восстановлен с сервера. Остальные события ТЗ (копии, сертификаты, диск)
добавятся своими шагами.

- `GET /api/v1/alerts[?state=open|acknowledged|resolved][&after=&limit=]` —
  любая роль; по умолчанию открытые, в порядке появления.
- `POST /api/v1/alerts/{id}/acknowledge {"occurrences": N}` — только
  Administrator; `N` — сколько повторений он видел. Если с тех пор было
  новое — 409 `alert_changed`, запись остаётся открытой: новое повторение
  нельзя отметить, не увидев. Отметка пишется в аудит (`alert.acknowledge`).

| Запрос | Кто может | Ответ |
|---|---|---|
| `POST /api/v1/setup` | владелец токена установки | 201; 401 — токен неверный/истёк; 409 — уже создан |
| `POST /api/v1/recovery` | владелец токена восстановления | 200 `{"username"}`; 400 — слабый пароль (токен не тратится); 401 `invalid_credentials` — токен неверный, истёк или использован |
| `POST /api/v1/sessions` | имя и пароль | 201 `{"token":"mimas_ses_…","role","stage","expires_at"}` — сессия `enrollment` или `second_factor`; с `"web":true` — cookie и `{"csrf_token","role","stage","expires_at"}`; 401; 429 + `Retry-After` |
| `POST /api/v1/sessions/current/second-factor` | сессия `second_factor` | 201 — полная сессия (`{"code"}`) или `recovery` (`{"recovery_code"}`); 401 `invalid_code` |
| `POST /api/v1/sessions/current/confirmation` | полная сессия | 200 `{"confirmed_until"}` — подтверждение на 5 минут; 401 `invalid_code` |
| `GET /api/v1/me/totp` | полная сессия | 200 `{"enabled","recovery_codes_left"}` |
| `POST /api/v1/me/totp/enrollment` | сессия `enrollment`, `recovery` или полная с подтверждением | 201 `{"secret","otpauth_uri","expires_at"}` — показывается один раз; 409 `totp_already_enabled` |
| `POST /api/v1/me/totp/enrollment/confirm` | те же | 201 `{"recovery_codes",…}` и новая сессия для ограниченной; 409 `no_totp_enrollment` |
| `POST /api/v1/me/totp/disable` | полная сессия | 204 — `{"password","code"}`, закрывает все сессии; 409 `totp_required` для последнего Administrator |
| `POST /api/v1/me/recovery-codes` | полная сессия, подтверждение | 201 `{"recovery_codes"}` — новый набор, старый отменён |
| `DELETE /api/v1/sessions/current` | любая роль | 204 — выход |
| `GET /api/v1/whoami` | любая роль или API-токен | 200, с `role` |
| `PUT /api/v1/me/password` | любая роль | 204; закрывает другие сессии учётной записи |
| `GET /api/v1/admins` | Administrator | 200, без паролей |
| `POST /api/v1/admins` | Administrator, подтверждение | 201; 409 `username_taken` |
| `PATCH /api/v1/admins/{id}` | Administrator, подтверждение | 204; `{"role"}` или `{"disabled"}`; 409 `last_administrator` |
| `POST /api/v1/api-tokens` | Administrator, подтверждение | 201 `{"id","token":"mimas_api_…",…}`, `expires_in` обязателен (до `8784h`) |
| `GET /api/v1/api-tokens` | Administrator | 200, без секретов; у токена `integration` — имя интеграции или `null` |
| `DELETE /api/v1/api-tokens/{id}` | Administrator, подтверждение | 204 — отзыв сразу |
| `GET /api/v1/users` | любая роль; scope `users:read` | 200 |
| `GET /api/v1/audit` | любая роль | 200 |
| `GET /api/v1/alerts` | любая роль | 200 `{"alerts","next_after"}` — «Требует внимания» |
| `GET /api/v1/recovery-mode` | любая роль | 200 `{"recovery_mode", "evidence"}` — отметка режима восстановления и сведения нод или `null` (ADR-0024) |
| `GET /api/v1/recovery-mode/rights?after=&limit=` | любая роль | 200 `{"rights","unreconciled","next_after"}` — несверенные права в текущем восстановлении; 409 `not_in_recovery` |
| `POST /api/v1/recovery-mode/rights/{id}/confirm` | Administrator, повторное подтверждение | `{version, reason}` → 200 `{"confirmed","already"}`; 409 `conflict` (другая версия или отозвано); 404 |
| `POST /api/v1/nodes/{id}/declare-unreachable` | Administrator, повторное подтверждение | `{reason}` → 200 `{"declared","already","leases_until","uncertain_rights",…}` — молчащая нода объявлена недоступной (ADR-0024 п. 7); 409 `not_in_recovery` / `epoch_not_advanced`; 404 |
| `POST /api/v1/recovery-mode/epoch-advance` | Administrator, повторное подтверждение | 200 `{"recovery_mode", "control_epoch"}`; 409 `epoch_advance_refused`; 503 `recovery_key_not_configured` |
| `POST /api/v1/alerts/{id}/acknowledge` | Administrator | 204 — `{"occurrences"}`; 409 `alert_changed`; 404 |
| `PUT /api/v1/entitlements/{external_id}` | токен интеграции, `entitlements:write` | 200; 409 `stale_version` / `event_id_reused` / `user_mismatch` |
| `GET /api/v1/entitlements/{external_id}` | токен интеграции, `entitlements:read` | 200; 404 |
| `GET /api/v1/entitlements?after=&limit=` | токен интеграции, `entitlements:read` | 200, `next_after` (строка с `restore_id`); курсор другого восстановления — 410 `cursor_reset` |
| `GET /api/v1/reconciliation` | токен интеграции, `entitlements:read` | 200 `{"recovery_mode"}`; в режиме ещё `restore_id`, `phase`, `unreconciled`, `completed` (ADR-0024 п. 7а) |
| `POST /api/v1/reconciliation/confirm` | токен интеграции, `entitlements:write` | 200 `{"results"}`: по праву `confirmed` / `update_required` / `conflict`; 409 `not_in_recovery` / `restore_mismatch` |
| `POST /api/v1/reconciliation/complete` | токен интеграции, `entitlements:write` | 200 `{"completed": true}`; 409 `reconciliation_too_early` / `reconciliation_incomplete` (`unreconciled`, `rights`) / `not_in_recovery` / `restore_mismatch` |

Ошибка любого запроса — стабильный код из каталога (`internal/api/errors.go`):
`{"error","message","text":{"ru","en"},"next":{"ru","en"},"correlation_id"}`.
Тот же `correlation_id` — в заголовке `X-Correlation-ID` и в строке журнала
запроса.

**Браузер (ADR-0023).** Вход с `"web":true` ставит cookie
`__Host-mimas_session` (`Secure`, `HttpOnly`, `SameSite=Strict`, `Path=/`).
Каждый изменяющий запрос с этой cookie должен нести `X-Mimas-CSRF` с
`csrf_token` из ответа входа — это отдельное случайное значение, не токен
сессии — и прийти со страницы админки (`Origin` из `web_origins`, иначе
`Sec-Fetch-Site: same-origin`). Заголовок `Authorization` эти проверки не
обходит: cookie вместе с `Authorization` отклоняется. Сессия, выданная для
cookie, не принимается как Bearer, и наоборот.

Токены передаются заголовком `Authorization: Bearer <токен>`. Сессия живёт
12 часов и закрывается после 30 минут бездействия. Scopes: `users:read`,
`entitlements:read`, `entitlements:write`; API-токен не может выпускать и
отзывать токены. После 5 неверных паролей за 15 минут вход под этим именем
закрыт на 15 минут, даже с верным паролем; блокировка хранится в БД и
переживает перезапуск. В БД — только `SHA-256` токенов и PBKDF2-хеш пароля
(600 000 итераций). Журнал запросов пишет метод, путь, статус и длительность;
заголовки, строку запроса и тело — никогда.

## Права от внешней панели (ADR-0018)

Токен для прав создаётся с полем `integration` и видит только права своей
интеграции:

```json
{"name":"billing","integration":"billing","scopes":["entitlements:read","entitlements:write"],"expires_in":"720h"}
```

Каждое изменение права — событие с уникальным `event_id` и версией:

```json
PUT /api/v1/entitlements/sub-42
{"event_id":"evt-1001","version":7,"user_handle":"alice","state":"active",
 "valid_until":"2027-01-01T00:00:00Z","quota_bytes":107374182400}
```

Ответ состоит из двух отдельных частей:

```json
{"event":   {"event_id":"evt-1001","version":7,"outcome":"applied","replay":false},
 "current": {"external_id":"sub-42","version":7,"state":"active","effective":"active", "...": "..."}}
```

`event` — сохранённый исход этого события, он не меняется никогда. `current` —
право сейчас; после более поздних событий оно может быть другим.

- Версия больше текущей — исход `applied`, 200, изменение применено целиком.
- Версия не больше текущей — исход `stale`, 409 `stale_version`; ничего не
  меняется. Так опоздавшее событие не расширяет доступ.
- Другой пользователь у того же права — исход `user_mismatch`, 409.
- Повтор того же `event_id` с тем же запросом — ничего не меняется; тот же
  исход и тот же статус, что в первый раз, `replay: true` и заголовок
  `Idempotent-Replay: true`. Тот же `event_id` с другим запросом — 409
  `event_id_reused`.
- Отзыв — то же событие со `state: "revoked"` и большей версией.
- `effective` в ответе: `active`, `expired` (срок прошёл), `suspended`, `revoked`.
- Сверка: `GET /api/v1/entitlements?after=<next_after>` возвращает права в
  порядке изменения; повторяйте, пока список не пуст. Номера изменений
  становятся видимыми строго по возрастанию, поэтому курсор не пропускает
  изменение, закоммиченное позже.
- `next_after` — непрозрачная строка (`<restore_id>:<номер>`, ADR-0024
  п. 5); передавайте её как есть. После восстановления панели из копии
  номера начинаются заново, поэтому курсор другого восстановления и курсор
  старого вида (число) получают 410 `cursor_reset`: прочитайте права с
  начала, без `after`.

## Ноды и управляющий endpoint (ADR-0019)

Необязательный блок настроек:

```json
"control": {"listen": "0.0.0.0:8443", "ca_key_file": "/etc/mimas/keys/node-ca.key",
            "ca_cert_file": "/etc/mimas/node-ca.crt", "server_names": ["panel.example.com"]}
```

1. Один раз создайте CA панели: `mimas-panel init-ca -config /etc/mimas/panel.json`.
   Ключ записывается в новый файл с правами `600` (существующий не
   перезаписывается), на экран выводится только отпечаток CA — его нода
   закрепляет при установке. Ключ CA обязательно входит в бэкап.
2. Administrator или Operator создаёт ноду и токен регистрации:
   `POST /api/v1/nodes {"name":"eu-1"}`, затем
   `POST /api/v1/nodes/{id}/enrollment-tokens {"expires_in":"1h"}` — токен
   показывается один раз, действует до 24 ч и только для этой ноды.
3. Нода присылает токен и свой CSR на `POST https://<control>/v1/enroll`
   и получает удостоверение `mimas://node/<id>` на 90 дней.
4. Дальше нода работает по mTLS: `POST /v1/hello`, `POST /v1/heartbeat`.
   Удостоверение проверяется по БД на каждом запросе; после
   `DELETE /api/v1/nodes/{id}/certificate` нода сразу получает 401.

### Команды нодам

- Нода объявляет в `POST /v1/hello` поле `"command_kinds": ["ping"]`.
- Администратор ставит команду: `POST /api/v1/nodes/{id}/commands
  {"kind":"ping","payload":{...},"deadline_in":"10m"}`. Вид, который нода не
  объявила, — 409 `unsupported_by_node`.
- Нода забирает команды `POST /v1/commands/poll` (по порядку, не больше 8,
  неподтверждённые — повторно и без изменений) и подтверждает
  `POST /v1/commands/ack {"acks":[{"command_id","seq","state":"applied"}]}`;
  `state` — `applied`, `failed` или `needs_check`.
- Состояние видно в `GET /api/v1/nodes/{id}/commands`; `blocked_reason`
  объясняет, почему доставка остановилась.
- Срок команды (ADR-0021 Н2): недоставленная к сроку — `expired` и не
  выдаётся; выданная без результата — `needs_check`. Ответ опроса несёт
  `floor` (все номера ниже завершены на панели) и `needs_check` (команды на
  сверку). Нода сверяет их из своего журнала: `POST /v1/commands/reconcile
  {"results":[{"command_id","seq","state","basis":"journal"}]}`.
  Administrator закрывает вручную (опасная операция: нужно подтверждение
  TOTP этой сессии, иначе 403 `confirmation_required`): `POST /api/v1/nodes/{id}/commands/{command_id}/resolve
  {"seq","state","reason","basis"}` — ничего не повторяет; `needs_check`
  занимает место в очереди до сверки.
- Основной транспорт — поток `POST /v1/stream` (только HTTP/2, NDJSON в обе
  стороны): панель присылает `command`, `ack_result`, `reconcile_result`,
  `floor`, `heartbeat_receipt`, `blocked`, `close`; нода — `ack`,
  `reconcile` и `heartbeat` с `nonce`. Опрос остаётся
  резервным путём с тем же контрактом. Молчание 30 с или отзыв удостоверения
  закрывают поток.
- Сертификат управляющего endpoint (ADR-0019, часть R17) обновляется в
  памяти при полном TLS-рукопожатии, когда осталось не больше семи дней
  срока. Перезапуск и повторная регистрация нод не нужны; уже открытый
  HTTP/2-поток продолжает работу. Временный сбой перевыпуска записывается
  в журнал, прежний сертификат используется только пока действителен.
  Это не ротация CA или удостоверения ноды; подробнее —
  [инструкция](../docs/runbooks/control-certificates.md).
- Access State (ADR-0020): нода забирает набор прав по версии —
  `POST /v1/access/pull` `{engine_instance, seq, hash}` (ответ `current`,
  `deltas` или `snapshot`) — и подтверждает применённую версию
  `POST /v1/access/applied`. Поток объявляет новую версию строкой `access`.
  Состояние для администратора — `GET /api/v1/nodes/{id}/access`.
- Учёт (ADR-0012): нода присылает пакеты `POST /v1/usage` и удаляет те, что
  не новее `acked_seq` из ответа. Расход права для внешней панели —
  `GET /api/v1/entitlements/{external_id}/usage` (`uncertain` — есть
  неизвестный хвост, он не считается свободным).
- Списки администратора — страницами: `?limit=` (до 500, по умолчанию 100)
  и `?after=` из `next_after` предыдущей страницы. Очередь команд ноды
  ограничена (ADR-0021): при переполнении — `429 queue_full`.
- Режим восстановления (ADR-0024 п. 3, шаг 8а): пока в базе стоит отметка
  `mimas.recovery_mode`, панель ничего не выдаёт. Канал нод отвечает 409
  `recovery_mode` на доставку Access State, разрешений и команд и на
  регистрацию, поток закрывается с причиной `recovery_mode`; API
  администратора не ставит новые команды в очередь (409 `recovery_mode`).
  `hello`, heartbeat, подтверждения и учёт принимаются. Отметку ставит
  только `restore` под владельцем схемы.
  [Отчёт](RECOVERY-MODE-REPORT.md).
- Аудит (MIM-SEC-004): `GET /api/v1/audit?limit=&after=&action=&target_id=`
  — сессия любой роли (ADR-0023), не API-токен. Журнал только дописывается; секретов в
  нём нет.
- Экспорт аудита (ADR-0025): `POST /api/v1/audit/export` — полная сессия
  Administrator со свежим подтверждением TOTP. Ответ — страница NDJSON.
  Фильтры и курсор те же, что у чтения; каждый экспорт записывается в аудит.
  `mimas-panel export-audit -url … -out …` скачивает журнал по HTTPS.
  [Инструкция и заголовки пагинации](../docs/runbooks/audit-export.md).
- Разрешения (ADR-0013): нода просит `POST /v1/leases` для прав своего
  Access State; срок — `authorization_lease_ttl`. Эпоха управления
  (ADR-0014): нода получает её при регистрации, сообщает в `hello`
  (`control_epoch`, обязательно); при другой эпохе — 409 на всех путях.

Проверить настройки без запуска:

```sh
mimas-panel -config /etc/mimas/panel.json -check-config
```

## Проверки

```sh
go test -race ./panel/...
# с настоящим PostgreSQL 18:
# роль из MIMAS_TEST_DATABASE_URL должна уметь CREATE DATABASE и CREATE ROLE:
# каждый тест создаёт свою базу и две свои роли — владельца и приложения (ADR-0025)
MIMAS_TEST_DATABASE_URL='postgres://…' MIMAS_TEST_DATABASE_REQUIRED=1 go test -race $(go list ./panel/... | grep -v /panel/e2e$)
# отдельно: сквозной тест перезапускает весь PostgreSQL, параллельно с другими его запускать нельзя
MIMAS_TEST_DATABASE_URL='postgres://…' MIMAS_TEST_RESTART_DB_CMD='…' go test -race ./panel/e2e
python3 panel/mutation_check.py
```

`/healthz` — процесс жив. `/readyz` — PostgreSQL отвечает в течение 2 с.
Подробности ошибок БД наружу не выдаются.

### Проверка перед слиянием PR #20

Новый регрессионный тест воспроизвёл приём лишних `]`/`}` после объекта
настроек (4 некорректных варианта). Вместо `Decoder.More` проверяется EOF
после второго Decode; пробелы после объекта разрешены. После исправления:
`go test -race -count=1 ./panel/...`, `go vet ./panel/...` и **18/18 мутаций**
прошли в WSL на Go 1.27.4. Возврат старой проверки — отдельная пойманная
мутация. Локальный запуск без URL БД пропускает интеграционный тест;
в задаче CI `panel` PostgreSQL 18 обязателен, пропуск запрещён.
