# Продолжение разработки после Claude — 27–29 ноября 2026

> **История передач.** Актуальная точка входа — [`docs/HANDOFF.md`](../HANDOFF.md), состояние — [`docs/PROJECT_STATE.md`](../PROJECT_STATE.md). Ниже — журнал прежних срезов; новые записи сюда не добавляются.

## Текущий срез

- **A1 шаг 10 (ветка `feat/a1-end-to-end`, поверх `feat/a1-command-outcomes`):** сквозной тест `panel/e2e/a1_test.go` и отчёт `panel/A1-REPORT.md` (сверка критериев плана, открытые проверки). В `feat/a1-command-outcomes` до этого исправлено замечание Codex: `Deliver` проверяет срок после ожидания блокировки (`expire(..., ids)` по `clock_timestamp()`). Следующее — CI и PR всей цепочки после сброса лимита Actions, затем A2/B по плану.
- **ADR-0021 Н1/Н2 (ветка `feat/a1-command-outcomes`, поверх `feat/a1-command-retention`):** исходы команд (`panel/OUTCOMES-REPORT.md`). В `panel/internal/commands/store.go`: `StateExpired`, `expire` (в транзакции `Deliver` и в `ExpireDue`), `Delivery.Floor`/`NeedsCheck`, `Reconcile` (нода, основание `journal`), `Resolve` (администратор из `audit.ActorFrom`), предел очереди с `needs_check`. Маршруты `/v1/commands/reconcile`, сообщения потока `reconcile`/`floor`, `POST /api/v1/nodes/{id}/commands/{command_id}/resolve`; фоновая `expireCommands` в `serve`; миграция `00012_command_outcomes.sql`. Агент: `AdvanceFloor`, `Reconcilable`, `CrashNextCommand`. Паузы в тестах — поле `Store.pause` (стадии `delivered`, `expired`). Журнал ноды на диске — R12.
- **R19 (ветка `feat/a1-command-retention`, поверх `feat/a1-read-api`):** очистка истории (`panel/RETENTION-REPORT.md`). `commands.Store.Purge`/`DefaultRetention`, фоновый запуск `purgeHistory` в `serve`, сторона ноды — `panel/internal/testagent/command.go` (`ApplyCommand`, высшая отметка, `PurgeCommandJournal`, `Restart`).
- **A1 шаг 9, часть 2 (ветка `feat/a1-read-api`):** аудит (`panel/AUDIT-REPORT.md`). Пакет `panel/internal/audit` (`Record` в транзакции изменения, автор из контекста: `audit.WithActor` в middleware API и управляющего endpoint), миграция `00011_audit.sql`, `GET /api/v1/audit`. Новое изменение — вызывайте `audit.Record` последним шагом своей транзакции.
- **A1 шаг 9, часть 1 (ветка `feat/a1-read-api`, поверх `feat/a1-lease`):** по обзору upstream (`Mimas upstream review/2026-11-30/REVIEW.md`). Пакет `panel/internal/page`, `usage.Store.Report`, предел очереди и счётчик `nodes.command_seq` в `panel/internal/commands`, миграция `00009_command_sequence.sql`, ADR-0021 (proposed). `nodes.List`, `commands.List`, `auth.ListAPITokens`, `accessstate.Status` принимают курсор и предел. Следующее — аудит.
- **A1 шаг 8 (ветка `feat/a1-lease`, поверх `feat/a1-ledger`):** разрешения и эпоха (`panel/LEASE-REPORT.md`). Пакет `panel/internal/leases`, маршрут `POST /v1/leases` (`panel/internal/control/leases.go`), эпоха — `nodes.Store.Guard`/`ReportEpoch`, миграция `00008_lease_epoch.sql`, агент — `panel/internal/testagent/lease.go`. `control.Handler` принимает `control.Stores`. Следующее — шаг 9.
- **PR #26 и #27 слиты в `main` 2026-11-30.**
- **A1 шаг 7 (ветка `feat/a1-ledger`, PR #28 в `main`):** ledger учёта (`panel/USAGE-REPORT.md`). Пакет `panel/internal/usage`, маршрут `POST /v1/usage` (`panel/internal/control/usage.go`), `GET /api/v1/entitlements/{external_id}/usage`, журнал агента `panel/internal/testagent/journal.go`, миграция `00007_usage_ledger.sql`. Следующее — шаг 8.
- **A1 шаг 6 (ветка `feat/a1-access-state`, поверх `feat/a1-stream`):** Access State (ADR-0020 accepted с границей «только изолированный A1», группы доступа — R18; `panel/ACCESS-STATE-REPORT.md`). Пакеты `panel/internal/access` (модель и хеш, общий с агентом), `panel/internal/accessstate` (панель), `panel/internal/testagent` (только тесты), миграция `00006_access_state.sql`, маршруты `/v1/access/pull|applied`, `GET /api/v1/nodes/{id}/access`. Следующее — шаг 7.
- **PR #23 и #24 слиты в `main` 2026-11-30;** #25 (5b, база `main`) и #26 (5c, база `feat/a1-commands`) открыты.
- **A1 шаг 5c (ветка `feat/a1-stream`, PR #26):** поток HTTP/2 (`panel/STREAM-REPORT.md`). `panel/internal/control/stream.go`, `Deliver`/`AckAs`/`SetKindsAs` в `panel/internal/commands`, `Guard` и `HeartbeatAs` в `panel/internal/nodes` (проверка удостоверения в транзакции изменения — по ревью Codex к PR #26). Тестовое окружение `control` собирается как панель (`server.New` + `api.AccessLog`). Следующее — шаг 6.
- **A1 шаг 5b (ветка `feat/a1-commands`, поверх `feat/a1-nodes`):** очередь команд (`panel/COMMANDS-REPORT.md`). Пакет `panel/internal/commands`, маршруты `/v1/commands/poll|ack` в `panel/internal/control`, `/api/v1/nodes/{id}/commands` в `panel/internal/api/nodes.go`, миграция `00005_commands.sql`. Следующее — 5c.
- **A1 шаг 5a (ветка `feat/a1-nodes`, поверх `feat/a1-entitlements`):** ноды и управляющий endpoint (ADR-0019 proposed, `panel/NODES-REPORT.md`). Пакеты `panel/internal/pki`, `panel/internal/nodes`, `panel/internal/control`, маршруты `panel/internal/api/nodes.go`, миграция `00004_nodes.sql`, команда `init-ca`, блок `control` в настройках. Следующее — 5b.
- **A1 шаг 4 (ветка `feat/a1-entitlements`, PR #23 в `main`; #21 и #22 слиты):** Entitlement API (ADR-0018 proposed, `panel/ENTITLEMENTS-REPORT.md`). Пакет `panel/internal/entitlements`, маршруты в `panel/internal/api/entitlements.go`, mock внешней панели — `panel/internal/api/mockpanel_test.go`, миграция `00003_entitlement_api.sql`. Следующее — шаг 5.
- **A1 шаг 3 (PR #22, слит в `main` 2026-11-29):** вход администратора, сессии, API-токены (ADR-0017 accepted с правками, `panel/AUTH-REPORT.md`). Новые пакеты `panel/internal/auth` (сервис, PBKDF2, токены) и `panel/internal/api` (`/api/v1`), миграция `00002_auth.sql`, команда `setup-token`. Тесты auth/api требуют PostgreSQL; мутации — `python3 panel/mutation_check.py` (64). Следующее — шаг 4 (Entitlement API).
- **A1 шаг 2 (ветка `feat/a1-schema-migrations`, от origin/main 4da801c):** схема v1 и миграции. На тестовом VPS установлен PostgreSQL 18.7 из PGDG (слушает только 127.0.0.1); тестовая роль `mimas_ci` (CREATEDB), строка подключения — только в `~/.mimas-ci-database-url` (600). Запуск интеграционных тестов на VPS: каталог `~/mimas-a1`, `MIMAS_TEST_RESTART_DB_CMD='sudo -n systemctl restart postgresql@18-main'`. Роли `mimas_ci` выдана `pg_signal_backend` (2026-11-29): без неё `DROP DATABASE … WITH (FORCE)` иногда падал «permission denied to terminate process» на фоновом процессе в тестовой базе. Диск VPS 6,8 ГБ: после прогонов освобождать кэш `go clean -cache`; харнесс мутаций использует свой временный GOCACHE.
- **A1 шаг 1 (ветка `feat/a1-panel-skeleton`):** каркас панели, PR поверх #19. Сборка и тесты Go — в WSL (`~/mimas-app`, Go `~/.local/mimas-xray-go`, кэши `~/.cache/mimas-app-{mod,go}`); локально в Windows Go нет.
- **A0 завершена 2026-11-29** (решения владельца — `docs/a0-owner-decisions.md`). Работа идёт по `docs/plan/a1-first-slice.md`, начиная с шага 1.
- **Claude 29.11, ветка `docs/a0-adr-package` (поверх PR #18):** пакет ADR-0011…0015 (proposed), итоговая сверка A0, решения владельца (`docs/a0-owner-decisions.md`), план A1 и подготовки выпуска (`docs/plan/a1-first-slice.md`). Новых исследований не проводилось. Следующее — ответы владельца, затем статусы ADR и шаг 1 плана A1.
- **Claude 29.11, ветка `spike/a0-01-readv-cost` (от 5fffe81):** измерена цена
  counted readv — READV-COST-REPORT.md, results-readv-cost-vps.json, код 55f6657.
  VPS 60/60 по 1 ГиБ: download CPU сервера ≈2,1× splice (+0,6 с/ГиБ), скорость
  −10…−14%; upload патч не меняет. Двухрежимный Vision (медленный ≈11–16 с/ГиБ)
  найден во всех вариантах, включая stock; механизм не установлен. Stock binary
  bd8c… взят из artifact CI run 46233977463 с проверкой SHA-256. На VPS очищен
  только кэш сборки Go (`go clean -cache`); каталог стенда
  `~/mimas-claude-readv-cost`, private config/keys в нём не сохраняются.
  **ADR-0009 accepted 2026-11-29:** counted readv — базовый путь MVP,
  частичный splice отложен; до production — многопоточная нагрузка, WAN/Happ,
  медленный режим Vision.
- **Claude 29.11, ветка `spike/a0-06-accounting-journal` (от 753e5ac, PR #14):**
  модель журнала учёта до ACK — `spikes/a0-06-journal/REPORT.md`. Симуляция
  300 seed и 25 SIGKILL: без потерь и удвоений, неизвестный хвост помечен `lost`.
  25 мутаций (fsync — слепое пятно). Тесты Go запускались на VPS
  (`~/mimas-claude-journal`), локально Go не установлен. **С настоящим Xray:**
  10/10 серий (`results-journal-xray-vps.json`, код 28141ed, стенд
  `spikes/a0-01-engine/journal_xray_probe.py`, каталог VPS
  `~/mimas-claude-journal/series`); HTTPS/Vision 10/10 (`results-journal-xray-tls-vps.json`,
  код e859a2f, каталог `series-tls`).
- **Claude 29.11, ветка `spike/a0-06-authorization-lease` (от PR #15):**
  AuthorizationLease на ноде — `spikes/a0-06-journal/LEASE-REPORT.md`,
  `results-lease-xray-vps.json`, код e9b7e3d, каталог VPS
  `~/mimas-claude-journal/series-lease`. 5/5 серий, 54 мутации. TTL MVP не выбран.
  Плавающая ошибка Python на Windows объяснена (таймаут bash), исправлена.
  **Отрицательный результат:** без Agent срок не действует (3/3,
  `results-lease-absence-vps.json`, код 9bc8aa7, каталог VPS `absence`).
- **Claude 29.11, ветка `spike/a0-01-engine-lease` (PR #18):** ADR-0010 A —
  срок внутри Xray. Сборка в WSL: `~/mimas-lease/src` (a4a3dff + overlay),
  Go `~/.local/mimas-xray-go`, кэши `~/.cache/mimas-xray-{mod,go}`; binary
  `c4fcd1d5…` совпал с CI и лежит на VPS `~/mimas-claude-readv-cost/bin/xray-lease`.
  Серии: `~/mimas-claude-journal/engine-series`. Без Agent 5/5, A–C/F 5/5.
  Дальше по A0: локальные сроки/квота
  (AuthorizationLease) на агенте, затем сверка выходных критериев A0.
- **Текущий backend c0efaf6**, binary **53f9cdd8…5fc8ec**: 95/95 VPS
  (20 HTTPS/TLS 1.3 counters, 20 HTTP counters, 55 отзывов) и 11/11 CI.
  Полный CI c0efaf6 — 5/5, run 46232537293; окончательный SHA/checks в PR #13.
  Рабочие task.Run горутины учитываются до последнего counter update;
  detached context сохраняет владельца. TLS выявил отдельный дефект: при
  splice активный поток передавал данные с неподвижным counter. Сохранён
  отрицательный результат 6bcd995/677f…; он не является успешной квотой.
  С персональными stats теперь counted readv, без них прямой TCP.ReadFrom
  путь сохранён. Цена counted readv для одного потока измерена (см. выше);
  многопоточная нагрузка не измерена.
  23 новых Go tests/22 мутации, полные vet/-race семи подсистем; 29 Python
  tests/7 counter + 7 overlay мутаций. Локальные/CI binaries совпали.
  ACCOUNTING-REPORT.md и results-accounting-live-*.json содержат все SHA,
  сырые агрегаты и метаданные. Ниже сохранена история прежних срезов.
- Завершён положительный эксперимент выборочного отзыва **внутри Xray**,
  upstream a4a3dff, overlay **f4dc6d6**. VPS **55/55** (25 Vision/25 Mux/5
  detached XUDP): 150 downloads Alice завершились, 150 Bob продолжаются;
  UDP 0/25 и 25/25, PID прежний. Общий outbound, один исходный IP, только rmu,
  без рестарта/SO_MARK/OS kill при отзыве. Stock-контроль остаётся активным.
  Канонический binary 8c6f… побайтно совпал с чистой LF-пересборкой и отдельно
  прошёл по 3 опыта в CI и на VPS. Основная серия использовала fd9c… из
  Windows CRLF checkout; SHA не смешивать. Полная атрибуция/метаданные:
  `spikes/a0-01-engine/INTERNAL-REPORT.md`, `results-internal-*.json`.
  Полные race tests, 17 Go мутаций; 24 Python tests Linux/10 overlay Windows,
  7 Python мутаций прошли. CI f4dc6d6, run 46184060672 — все 5 jobs успешны;
  итог recipe/checks сверять по текущему SHA PR #13.
  **ADR-0008 accepted:** владелец 2026-11-28 подтвердил сопровождение своей сборки.
  Agent не начат, весь A0 и TTL/ledger/сквозной отзыв не закрыты. Happ с патчем
  не проверен; прежняя проверка телефона относится к stock-серверу.
- A0-02 resource admission: код `02f834b`, 56 мутаций и 8 proxy пойманы,
  Go 1.24.13 -race/Nginx прошли. Windows50→VPS: 3000/3000 без дублей,
  50 потерянных ACK, все online через 2929.939 мс после 30-секундного blackhole.
  Ограничения TCP/HTTP/частоты/очередей описаны в `RESOURCE-REPORT.md`;
  это бюджеты спайка, не cap RSS и не полный anti-DoS. CI сверять по текущему
  SHA в checks PR #13; ссылка/итог также фиксируются в описании PR.
  Старые часовые цифры относятся к прежнему SHA.
- ADR-0006: владелец выбрал исследование выборочного отключения до агента.
  Общий рестарт не принят. Проверен путь SO_MARK + rmu + user→blackhole +
  закрытие sockets: 25 TCP/5 UDP повторов, Bob сохраняет доступ, но 11/25 TCP
  клиентов не завершились за 10 с; дополнительный точный опыт сохранил ESTAB
  его download. Этот путь строгий TCP-close не подтвердил. Код стенда b1d78b6,
  точной диагностики 713d8d5; SELECTIVE-REPORT.md и JSON сохранены. Положительный
  результат внутреннего патча описан выше отдельно; он не исправляет старые
  отрицательные измерения и не означает принятие общего рестарта.

- Новый код канала: `e056e43`, лимиты envelope/HTTP/batch и исправление JSON
  checksum; Go 1.24.13 -race, настоящий Nginx, fuzz 59753 входа и 37 мутаций
  прошли локально. Новый WAN smoke: 3000/3000 без дублей, 50 потерянных ACK,
  восстановление 30-секундного blackhole за 2999.970 мс. JSON сохранены;
  итоговый CI проверяется отдельно — `WIRE-REPORT.md`.
- Реальная сеть Windows50→VPS: 10 минут, 3000/3000 без дублей, минутный
  blackhole, healthy p95 180.299 мс. Итог и три JSON — `WAN-REPORT.md`.
- Nginx polling/mTLS: 20 команд двум Node, 8 мутаций — `NGINX-REPORT.md`.
- Часовой loopback run `46130967282` на `c7099ab` успешен: 17100/17100
  без дублей, healthy p95 49.086 мс, наблюдённый RSS 101.69 МиБ. Агрегат и
  ограничения — `SOAK-REPORT.md`. Канал не менялся между
  `c7099ab` и `cb482c8`, добавлены стенд WAN и fixture прежнего v2.
- Владелец принял **ADR-0007** 2026-11-28, коммит `b90284b`; ТЗ теперь
  v0.10.2. ADR-0005/0006 остаются proposed. Реальные Agent/ledger/lease,
  production rate/memory budgets, настоящая смена NAT и полная нагрузка впереди.

## Рабочая точка

- Репозиторий: `1MIshots/Mimas`, приватный. ТЗ v0.10.3: `docs/spec/mimas-tz.md`.
- Ветка продолжения: `spike/a0-01-revocation`. Рабочая папка Codex:
  `C:\Users\mansu\Documents\ChatGPT\Mimas panel`.
- Ветка объединяет без переписывания истории работу PR #8–12: установщик,
  `net remove`, изоляцию unit, проверенную подписку Happ и сводку A0.
  Конфликты CHANGELOG/CLAUDE разрешены с сохранением актуальных результатов.
- Исходная папка Claude: `C:\Users\mansu\Documents\Mimas`, ветка
  `spike/a0-01-sessions`. Там остался исходный `sessions.sh` одновременно
  в индексе и с дополнительными незакоммиченными правками. Codex прочитал
  и скопировал его, исходную папку не менял. Перед сменой её ветки следует
  сохранить этот черновик, включая индекс, например отдельным `git stash push`.
- SSH-алиас тестового сервера — `mimas-test`. Старые каталоги и результаты
  Claude сохранены. Новый эксперимент находится в
  `/home/mimas-test/mimas-codex-a0-01`, рабочие файлы — в `run/`.
  Файлы `cfg/` содержат одноразовые секреты и не публикуются.
- Внутренний Xray-спайк использует отдельный scratch
  `/home/mimas-test/mimas-codex-selective-internal`. Проверенные server binaries
  сохраняются для воспроизведения, тестовые дочерние процессы после серии
  остановлены. Не публиковать private temporary config/keys; артефакты CI
  содержат только binaries/checksums/агрегат. Root Go модуль по-прежнему stdlib.
- Счётный спайк: `/home/mimas-test/mimas-codex-selective-accounting`.
  server 677f… сохранён как промежуточный, 53f9… — исправленный counted path.
  Все финальные дочерние процессы остановлены, слушает только SSH; private
  TLS/REALITY keys из temporary fixture не входят в repo или CI artifacts.

## Что уже проверено

Happ **4.11.2 (1751), Android 16**, Xray 26.10.31: настоящий импорт, подключение,
обновление, заголовки статуса, метаданные и ответ 410 проверены владельцем
25 ноября. Отчёт — `spikes/a0-03-client/REPORT.md`. В матрице этот результат
сохранён. Стенд подписки после проверки остановлен; повторная проверка телефона
для этой же комбинации не требуется из-за перехода между агентами.

Последняя работа Claude — незавершённая фиксация A0-01, часть 3. Скрипт уже
запускался на VPS, результаты остались вне Git. Codex продолжил именно его:
убрал ограничение скорости на стороне curl (оно создавало хвост буфера),
добавил медленный источник, обязательную проверку двух живых потоков,
строгий учёт числа замеров и проверку рестартов с 1000 пользователями.

Результаты и ограничения: `spikes/a0-01-engine/REPORT.md` и
`results-part3-vps.md`. Предложение по принудительному отключению — **ADR-0006**.
Оно остаётся `proposed`: общий рестарт затрагивает остальных пользователей.
Владелец 2026-11-28 выбрал сначала исследовать выборочное отключение до агента;
общий рестарт не принят.

После следующего запроса владельца продолжены A0-06 и A0-02:

- В квотах воспроизведены и исправлены потеря uint64 через float64, приём
  некорректных snapshot, частичная сверка и утрата истории после 32 закрытых
  lease. При неполной истории восстановление блокируется, неизвестный расход
  не возвращается в остаток.
- `spikes/a0-06-restore`: настоящий age 1.3.2, два независимых ключа, внешний
  доверенный хеш и строгий архив. В CI PostgreSQL 18.7 восстановлен обоими
  ключами после удаления исходной БД; KEK/DEK/значение проверены, квота не
  выдаётся повторно. 7 мутаций пойманы, включая обязательное завершение age.
- `spikes/a0-02-channel/NETWORK-REPORT.md`: Windows↔VPS через SSH local
  forwarding (3259 мс) и напрямую Ethernet → публичный 443 VPS (1900 мс):
  на каждом пути 60 команд/60 уникальных выполнений, TCP-close до ACK,
  повторное чтение журнала и polling. Не путать чтение журнала новым объектом
  Agent с аварией процесса посреди записи.
- Прежние «прямые» таймауты из Windows/WSL шли по обычному маршруту компьютера
  через Happ TUN. Привязка исходного адреса к Ethernet дала успешный полный
  прогон. Затем на том же бинарнике/Panel обычный путь снова дал таймаут,
  Ethernet — TLS/HTTP 403 уже потраченного токена, ожидаемый результат.
  Точный сбой внутри пути Happ неизвестен. Локальный 443 в момент наблюдения
  не слушался; исходящий клиент использовал локальный 52862 и удалённый 443.
- В диагностике есть `--server-name` (SAN/SNI) и `--source-ip` (исходный адрес
  одного процесса). `EnrollNodeWithDialer` сохраняет CA pin и проверку имени;
  тот же dialer используется для enrollment и mTLS. Регрессионные тесты
  проверяют токен, CA и адрес каждого сокета; три мутации включены в CI. Глобальные маршруты,
  состояние Happ, SSH и firewall не менялись. Длительный простой/NAT, Nginx,
  50 нод пока не подтверждены; heartbeat и контракты 2/1 завершены следующим шагом.
- `spikes/a0-02-channel/HEARTBEAT-REPORT.md`: периодический heartbeat в потоке и
  polling, отдельные liveness/надёжность часов, снимок во время применения,
  хеш/статус, защита от старой эпохи и повторного heartbeat. Прямой прогон
  Windows→Ethernet→443: 60/60, 10 heartbeat, конечный хеш/версия, 2355 мс.
  13 мутаций пойманы. Шесть файлов настоящего прежнего клиента из `89cf0cc`
  сохранены в `testdata/legacyv1`, совпадение с Git и SHA-256 проверено.
  Контракты 2/1 работают на stream/poll; unsupported версии/операции оставляют
  рабочую ревизию. Новый Hello endpoint требует обновлять сначала Panel.
  Старый клиент не умеет heartbeat — не отмечать его online по одному Hello.
  Это не совместимость двух production Agent и не реализация AuthorizationLease.
- Последующие проверки: минутный blackhole Windows→VPS — 60/60 уникальных
  выполнений, 77 heartbeat; Nginx 1.24 — 20 команд двум Node, 8 мутаций и
  отрицательные проверки изоляции идентичности. Результаты и JSON находятся в
  `NETWORK-REPORT.md` и `NGINX-REPORT.md`. Исходные папки Claude сохранены.

## Проверки изменения

Следующий шаг Codex: `SOAK-REPORT.md`, `cmd/mimas-channel-soak`, отдельный
workflow `channel-soak.yml` для ветки `spike/a0-02-soak`. Есть короткий тест с
настоящим TCP blackhole, сроки ожидания/receipt heartbeat и окно 8 команд.
Воспроизведён и исправлен отказ старой очереди по clock skew; deadline не
продлевается. CI на c7099ab прошёл все четыре job (24 мутации канала);
добавлен и пойман 25-й мутант совместимости прежнего v2; полный CI cb482c8
успешен, включая -race, vet, gofmt, arm64 и все 25 мутаций. Часовой
run **46130967282** на c7099ab завершён успешно: **17100 уникальных выполнений,
50 потерянных ACK, 50 offline, все online через 11990.441 мс после двухминутного
blackhole**. RSS 101.69 МиБ и CPU 0.6703% относятся к одному процессу со всеми
эмуляторами, не к полной системе. Агрегат `results-hour-ci.json` скопирован из
artifact с проверкой SHA-256. Ветка `spike/a0-02-soak` сохраняет источник этого
эксперимента; push туда запускает новый час. Первый часовой запуск остановлен из-за
найденного CI пробела CloseIdleConnections, в итог не засчитан. Все 5000
доступов этого теста — синтетические digest, не пользователи PostgreSQL.

Дополнительно `cmd/mimas-channel-wan` проверяет 50 Windows Node на реальном
VPS в течение 10 минут с минутным blackhole только тестового listener. У каждой
Node свой сертификат, журнал и 100 digest. Короткий тест сначала поймал
преждевременное закрытие последнего ACK самим стендом; исправлен graceful
shutdown, затем три прогона Go 1.24.13 -race прошли. Это не авария процесса,
не настоящая смена NAT и не нагрузка полной панели. Итог повторного реального
запуска: **3000/3000 без дублей, 50 потерянных ACK, healthy p95 180.299 мс,
все online через 3589.981 мс**. Сервер/Windows/метаданные сохранены в
`results-wan-*.json`; подробности — `WAN-REPORT.md`. Первый реальный подход
завершился на enrollment без сохранённой подробной причины и не засчитан.
После успеха тестовая служба остановлена, слушает только SSH, Happ активен.

ADR-0007 принят владельцем 2026-11-28: HTTP/2/NDJSON + HTTPS polling,
прямой mTLS в Go. §3.1 и §17.1 ТЗ обновлены; доверие установщика ADR-0005
этим решением не утверждено. Принятый ADR далее не переписывать.
Найденный пробел byte limits исправлен следующим шагом `WIRE-REPORT.md`:
ограничены оба транспорта, HTTP-хвосты, число batch и исходящие handshake;
Enqueue считает checksum по канонической передаваемой сериализации. В A1
по-прежнему нужны частотные и общие бюджеты peer, persistent ledger/очереди и
согласование размеров/chunking. Спайк не является production endpoint.

```sh
python3 -m unittest discover -v -s spikes/a0-01-engine -p 'test_*.py'
bash -n spikes/a0-01-engine/sessions.sh
shellcheck -S error spikes/a0-01-engine/sessions.sh
gofmt -l .
go vet ./...
go test -race -count=1 ./...
MIMAS_AGE_REQUIRED=1 go test -v ./spikes/a0-06-restore
python3 spikes/a0-06-restore/mutation_check.py
python3 spikes/a0-02-channel/mutation_check.py
GOOS=linux GOARCH=arm64 go build ./...
```

Python использует только стандартную библиотеку. Его проверки включены в CI.
Прогон реального Xray запускается отдельно по инструкции в README спайка,
не автоматически на рабочем сервере.

## Следующая работа

1. **ADR-0008 принят владельцем 2026-11-28.** Непрерывный counter/последние
   bytes/reset/re-add доказаны компонентно на c0efaf6: ACCOUNTING-REPORT.md.
   Дальше A0-01/06 — локальные сроки/квота, аварии вокруг финальной сверки,
   режимы Vision при upload. Цена counted readv одного потока измерена
   (READV-COST-REPORT.md). Cumulative/last-seen/epoch сохраняются надёжно до ACK;
   read/reset не заменяет ledger, re-add по email не создаёт новую эпоху.
   Общий рестарт ADR-0006 не принят. Agent начинается после
   сверки остальных выходных критериев A0. Для A1 остаются
   постоянный Access State, доверенная идентичность/capability сборки, учёт
   последних bytes, TTL/часы/квоты и аварийная политика при незавершённом revoke.
2. Реальная смена NAT/IP и выпуски постоянного Agent. Часовой канал и 10 минут
   Windows50→VPS завершены, результаты сохранены в SOAK/WAN-REPORT.md.
   Прямой Ethernet-путь подтверждён; точный сбой обычного пути через Happ
   остаётся отдельным вопросом, не считать его ошибкой протокола без проверки.
3. Закрыть решения §17.1: TTL после испытаний, место хранения офлайн-ключа,
   ADR-0005, лицензия, time-box и ответственные люди.
   Канал ADR-0007 и путь сборки ADR-0008 уже приняты; повторно не согласовывать.
4. `net remove` на живом VPS требует отдельного согласия на SSH/firewall;
   обычные тесты установщика во временном корне разрешены.
5. Foundation A1 начинается после сверки `docs/a0-summary.md`. Принятые ADR
   не переписываются; новые решения оформляются отдельно.

Компонентный restore не заменяет полный restore готовой панели: production
ledger/схема, ключевой процесс владельца, доверенный реестр хешей и сроки
доступа на настоящем агенте остаются непроверенными.

Слияние в `main` выполняет владелец (CLAUDE.md, правило Git). Рабочая панель
ClickHide и другие серверы в эту работу не входят.
