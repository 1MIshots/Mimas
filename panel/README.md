# Mimas Panel (Foundation A1)

Шаг 1 плана [a1-first-slice.md](../docs/plan/a1-first-slice.md): настройки,
проверка PostgreSQL 18 и HTTP-сервер с `/healthz` и `/readyz`. Это ещё не
рабочая панель: прав, нод и интерфейса пока нет.

## Настройки

`/etc/mimas/panel.json` (принимается только этот набор полей):

```json
{
  "listen": "127.0.0.1:8080",
  "database_url_file": "/etc/mimas/database-url",
  "authorization_lease_ttl": "<значение после измерений восстановления>",
  "shutdown_timeout": "10s"
}
```

- `authorization_lease_ttl` обязателен и не имеет значения по умолчанию:
  значение для выпуска выбирается после измерений M1–M7 (ADR-0013).
  Допустимо от `1m` до `168h`.
- Строка подключения к БД лежит в отдельном файле `database_url_file`,
  одной строкой, с правами `600`. В JSON, переменных окружения и логах
  её нет.
- `listen` — явный адрес и порт. Наружу панель выходит через Nginx.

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

Проверить настройки без запуска:

```sh
mimas-panel -config /etc/mimas/panel.json -check-config
```

## Проверки

```sh
go test -race ./panel/...
# с настоящим PostgreSQL 18:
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
