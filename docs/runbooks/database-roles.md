# Роли базы данных панели: установка и перевод установки A1

Обновлено **2026-12-02**. Решение — [ADR-0025](../adr/0025-audit-retention-database-roles.md)
(принят владельцем 2026-12-02). Отчёт о проверке — [`panel/DB-ROLES-REPORT.md`](../../panel/DB-ROLES-REPORT.md).

## Что это и зачем

У панели две роли PostgreSQL:

| Роль | Кто под ней работает | Что может |
|---|---|---|
| `mimas_owner` | только `mimas-panel migrate` | владеет схемой `mimas`, создаёт и меняет таблицы |
| `mimas_app` | `mimas-panel serve` и `setup-token` | только читать и менять данные; журнал аудита — только читать и дописывать |

Если панель взломают, у злоумышленника будут права `mimas_app`: он не
сможет стереть или переписать журнал аудита, отключить его защиту или
поменять схему. `serve` сам проверяет это при запуске и **не запустится**
под владельцем, суперпользователем или другой слишком сильной ролью
(ADR-0025, решение В19).

В настройках панели две строки подключения, каждая в своём файле с
правами 600:

```json
{
  "database_url_file": "/etc/mimas/database-url",
  "migrate_database_url_file": "/etc/mimas/migrate-database-url",
  "audit_retention_days": 365
}
```

- `database_url_file` — строка `mimas_app`; её читает `serve`.
- `migrate_database_url_file` — строка `mimas_owner`; её читает только
  `migrate`. `serve` этот файл не открывает, и его служба его даже не
  получает.
- `audit_retention_days` — сколько дней хранить журнал аудита: по
  умолчанию 365, не меньше 90, не больше 3650. Старые записи раз в час
  удаляет функция владельца, каждый раз оставляя запись «удалено N
  записей до T».

## Новая установка

Все команды — **на сервере панели**, под пользователем с `sudo`.

1. Создайте роли и базу (пароли придумывает сама команда и сразу пишет в
   файлы 600; на экран они не выводятся):

   ```sh
   sudo install -d -m 700 /etc/mimas
   OWNER_PW=$(openssl rand -hex 24); APP_PW=$(openssl rand -hex 24)
   sudo -u postgres psql -v ON_ERROR_STOP=1 \
     -c "CREATE ROLE mimas_owner LOGIN PASSWORD '$OWNER_PW'" \
     -c "CREATE ROLE mimas_app LOGIN PASSWORD '$APP_PW'" \
     -c "CREATE DATABASE mimas OWNER mimas_owner"
   # файлы создаются пустыми и сразу 600: пароль ни на миг не лежит в открытом файле
   sudo install -m 600 /dev/null /etc/mimas/migrate-database-url
   sudo install -m 600 /dev/null /etc/mimas/database-url
   echo "postgres://mimas_owner:$OWNER_PW@127.0.0.1:5432/mimas" | sudo tee /etc/mimas/migrate-database-url >/dev/null
   echo "postgres://mimas_app:$APP_PW@127.0.0.1:5432/mimas" | sudo tee /etc/mimas/database-url >/dev/null
   unset OWNER_PW APP_PW
   ```

2. Примените миграции **под владельцем**:
   `sudo mimas-panel migrate -config /etc/mimas/panel.json`.
   Должно получиться: `applied migrations [...]; schema is at version 15`.
   Если роли `mimas_app` нет, миграция остановится с понятной ошибкой
   `role mimas_app does not exist`.
3. Запустите `serve` как обычно. В журнале службы должно быть
   `mimas-panel listening`. Если вместо этого
   `the database role is not allowed to serve`, значит, `database_url_file`
   указывает не на `mimas_app` или у `mimas_app` есть лишние права: текст
   ошибки называет, какие именно.

## Перевод существующей установки A1 (одна роль)

В A1 у панели была одна роль: она владела схемой и под ней же работал
`serve`. Эта роль становится **владельцем**, а для `serve` создаётся
`mimas_app`.

**Сначала — на копии.** Порядок ниже один раз выполняется на копии базы
(`pg_dump` → новая база), и только потом — на рабочей. На тестовом VPS
это делает скрипт [`panel/tools/rehearse-a1-roles.sh`](../../panel/tools/rehearse-a1-roles.sh)
(результат — в [`panel/DB-ROLES-REPORT.md`](../../panel/DB-ROLES-REPORT.md)).

1. Остановите панель: `sudo systemctl stop mimas-panel`.
2. Сделайте копию базы. `pg_dump` работает от имени `postgres`, а у
   `postgres` нет доступа к `/root`, поэтому файл создаёт оболочка root, а
   `pg_dump` пишет в неё (так копия сразу получается с правами 600):

   ```sh
   sudo sh -c 'umask 077 && sudo -u postgres pg_dump --format=custom mimas > /root/mimas-before-roles.dump'
   echo "код завершения: $?"                                  # должно быть 0
   sudo stat -c '%a %U:%G %s' /root/mimas-before-roles.dump  # должно быть 600 root:root и размер больше 0
   sudo sh -c 'sudo -u postgres pg_restore --list < /root/mimas-before-roles.dump' | grep -c 'TABLE DATA'  # число больше 0
   ```

   Если код не 0 или файла нет — дальше не идите.
3. Создайте `mimas_app` и её файл (имя старой роли подставьте своё вместо
   `<старая роль>`; оно есть в старом файле строки подключения):

   ```sh
   APP_PW=$(openssl rand -hex 24)
   sudo -u postgres psql -v ON_ERROR_STOP=1 -c "CREATE ROLE mimas_app LOGIN PASSWORD '$APP_PW'"
   sudo install -m 600 /dev/null /etc/mimas/database-url.new
   echo "postgres://mimas_app:$APP_PW@127.0.0.1:5432/mimas" | sudo tee /etc/mimas/database-url.new >/dev/null
   unset APP_PW
   ```

4. Старый файл строки подключения (роль A1) станет файлом владельца:
   `sudo mv /etc/mimas/database-url /etc/mimas/migrate-database-url`, затем
   `sudo mv /etc/mimas/database-url.new /etc/mimas/database-url`. В
   `/etc/mimas/panel.json` добавьте
   `"migrate_database_url_file": "/etc/mimas/migrate-database-url"`.
5. Обновите программу и примените миграции:
   `sudo mimas-panel migrate -config /etc/mimas/panel.json`. Должно
   получиться: `applied migrations [13 14 15]`. Миграция 13 выдаёт права
   `mimas_app`, миграция 14 добавляет очистку журнала и счётчики
   неудачных входов, миграция 15 хранит в счётчике блокировки ключ имени
   вместо самого имени (действующие блокировки сохраняются).
6. Если старая роль A1 — суперпользователь или может создавать базы и
   роли, отберите эти атрибуты: владельцу схемы они не нужны
   (`ALTER ROLE <старая роль> NOSUPERUSER NOCREATEDB NOCREATEROLE`).
7. Запустите панель: `sudo systemctl start mimas-panel`. Проверьте:
   - в журнале службы — `mimas-panel listening`;
   - вход администратора работает, ноды и права на месте;
   - журнал аудита на месте (страница `GET /api/v1/audit`).
8. Если что-то не так — **откат**. База пересоздаётся целиком:
   `pg_restore --clean` удалил бы только то, что есть в копии, и оставил бы
   объекты новых миграций.

   ```sh
   sudo systemctl stop mimas-panel
   sudo -u postgres dropdb mimas
   sudo -u postgres createdb -O <старая роль> mimas
   sudo sh -c 'sudo -u postgres pg_restore --exit-on-error --single-transaction -d mimas < /root/mimas-before-roles.dump'
   echo "код завершения: $?"   # должно быть 0
   sudo mv /etc/mimas/database-url /etc/mimas/database-url.mimas_app
   sudo mv /etc/mimas/migrate-database-url /etc/mimas/database-url
   ```

   Уберите `migrate_database_url_file` из `/etc/mimas/panel.json`,
   поставьте прежнюю версию программы и запустите её. Роль `mimas_app`
   можно оставить: без прав в базе она ничего не может.

**Тестовый кластер, где `mimas_app` уже есть как группа** (так делают
тесты: `dbtest` создаёт `mimas_app` без входа и свои роли для каждого
теста). Вместо `CREATE ROLE mimas_app LOGIN …` создайте вход-роль, которая
входит в группу: `CREATE ROLE <имя> LOGIN PASSWORD '…' IN ROLE mimas_app`.
Права миграции выданы группе, и вход-роль получает их через членство.

## Проверка прав вручную (по желанию)

Под `mimas_app` (`psql "$(sudo cat /etc/mimas/database-url)"`) эти
команды должны **отказать**:

```sql
UPDATE mimas.audit_events SET outcome = 'x';      -- permission denied
DELETE FROM mimas.audit_events;                     -- permission denied
TRUNCATE mimas.audit_events;                        -- permission denied
ALTER TABLE mimas.audit_events DISABLE TRIGGER audit_events_no_change;  -- must be owner
CREATE TABLE mimas.extra (id int);                  -- permission denied
```

## Что прислать, если не получилось

Текст ошибки из `sudo journalctl -u mimas-panel -n 50` и вывод
`mimas-panel migrate`. Строки подключения и пароли **не присылайте**.
