# Архитектурные решения (ADR)

Новое решение — копия `0000-template.md` со следующим номером. Принятый ADR не переписывается: новое решение оформляется отдельным ADR со статусом `superseded by`.

| № | Решение | Статус | Пункт §17.1 |
|---|---|---|---|
| [0001](0001-mvp-scope.md) | Состав MVP и измеримые цели | accepted | 1, 8 (бюджеты) |
| [0002](0002-postgresql-migrations-restore.md) | PostgreSQL 18, goose, pg_dump, роли БД | accepted | 6 |
| [0003](0003-keys-secrets-backup-encryption.md) | KEK/DEK, токены, age-шифрование бэкапов | accepted | 6 |
| [0004](0004-repository-and-workflow.md) | Monorepo, порядок работы; лицензия — открыта | accepted / лицензия: решение до публикации (владелец 2026-11-29, 7-А) | 7 |
| [0005](0005-node-installer-trust-and-network-changes.md) | Доверие при установке ноды, транзакция SSH/firewall | accepted | — (A0-04) |
| [0006](0006-access-state-and-forced-revocation.md) | Access State и общий рестарт для принудительного отзыва | rejected (заменён 0008, 0010) | 3, 4 |
| [0007](0007-control-channel-transport-and-trust.md) | HTTP/2/polling, mTLS и доверие прокси | accepted | 2 |
| [0008](0008-selective-xray-revocation-build.md) | Поддерживаемая сборка Xray для выборочного отзыва | accepted | 3, 4 (частично; TTL/модель ещё открыты) |
| [0009](0009-counted-readv-accounting-path.md) | Counted readv как базовый путь учёта для MVP; условия production-выпуска | accepted | 3, 8 (бюджеты) |
| [0010](0010-lease-enforcement-without-agent.md) | Соблюдение AuthorizationLease без живого Agent (срок внутри сборки Xray) | accepted (вариант A; строгий режим подтверждается испытаниями) | 3, 4 |
| [0011](0011-data-model-rights-access-state.md) | Модель данных прав, Access State, изоляция учётных данных | accepted | 4 |
| [0012](0012-accounting-ledger-and-quota-leases.md) | Учёт трафика, ledger и байтовые бюджеты; хранилище агента | accepted (SQLite modernc, проверки до фазы B) | 4 |
| [0013](0013-authorization-lease-strict-mode.md) | AuthorizationLease: строгий режим, часы, TTL как параметр | accepted (6.1 открыто до измерений) | 3, 4 |
| [0014](0014-control-epoch-fencing-recovery-key.md) | Эпоха управления, fencing, офлайн-ключ восстановления | accepted (копии ключа — задача до эксплуатации) | 4, 6 |
| [0015](0015-mimas-spec-overrides-engine-adapter.md) | Mimas Spec, overrides, интерфейс Engine Adapter | accepted | 5 |
| [0016](0016-go-toolchain-version.md) | Версия Go модуля — 1.27 (pgx/goose требуют ≥1.25/1.26, 1.24 без поддержки) | accepted | 2026-11-29 |
| [0017](0017-administrator-authentication-a1.md) | Вход администратора, сессии и API-токены A1 (PBKDF2, токен установки, блокировка перебора в БД) | accepted (владелец 2026-11-29, с правками; восстановление доступа — R16) | — (A1 шаг 3) |
| [0021](0021-command-queue-bounds-and-retention.md) | Пределы очереди команд ноды, номер из счётчика, хранение и очистка истории, порог свежести учёта | accepted (пределы предварительные до R10) | — (A1 шаг 9, обзор upstream) |
| [0020](0020-access-state-delivery.md) | Доставка Access State: синхронизация по версии, хеш канонических байт; «все права на каждой ноде» — только изолированный A1 | accepted (владелец 2026-11-30; группы доступа до реальных клиентов — R18) | — (A1 шаг 6) |
| [0019](0019-node-enrollment-and-panel-ca.md) | Регистрация ноды, CA панели (ключ в файле 600), удостоверение по БД на каждом запросе | accepted (владелец 2026-11-30; обновление сертификата endpoint — R17) | — (A1 шаг 5a) |
| [0018](0018-entitlement-api-contract.md) | Контракт Entitlement API: версия и `event_id`, токен интеграции, сверка по курсору | accepted (владелец 2026-11-30) | — (A1 шаг 4) |
| [0022](0022-web-interface.md) | Веб-интерфейс: React + TypeScript, Node только для сборки, встраивание в бинарник, CSP, проверки доступности | **accepted** (владелец 2026-12-03: В1-а, В8-б, В10-а, В11-а, В12-а — `qrcode-generator`, В13-а); UI по этапам | — (A2) |
| [0023](0023-roles-totp-web-sessions.md) | Роли Administrator/Operator/Read-only, TOTP, веб-сессии, CSRF, каталог ошибок | **accepted** (владелец 2026-12-02: В2-а, В3-а, В14-а, В15-а; CSRF-токен отдельный, `needs_check` — опасная операция); дополняет 0017 | — (A2) |
| [0024](0024-recovery-mode-epoch-advance.md) | Режим восстановления, `EpochAdvance`, `DeclareUnreachable`, счётчики после restore | **accepted** (владелец 2026-12-03: В6-а и копии в Telegram отдельным ADR, В16-а, В17-в, В18-а); **уточняет и ужесточает ADR-0014**, не заменяет его | — (A2) |
| [0025](0025-audit-retention-database-roles.md) | Роли БД `mimas_owner`/`mimas_app`, срок хранения и экспорт аудита | **accepted** (владелец 2026-12-02: В5 — 365/90 дней, В19 — отказ под владельцем или избыточно привилегированной ролью); порядок ввода ролей ADR-0002 | — (A2, R24) |
| [0026](0026-access-policies-admin-recovery.md) | Три политики доступа (администратор, интеграция, ноды) и восстановление доступа администратора | **accepted** (владелец 2026-12-03: В4-а, В20-а, В21-а, В23-а; дополнено защитой от потока запросов); вход по своему имени хоста и HTTPS | — (A2, R16) |
| [0027](0027-column-classes-encrypted-writes.md) | Классы колонок схемы и порядок записи зашифрованных значений | accepted (владелец 2026-12-02; В22); **уточняет ADR-0003**, не заменяет его | — (A2) |
| [0028](0028-login-throttle-hmac-key.md) | Отдельный HMAC-ключ счётчиков входа (назначение `login-throttle`), ленивый переход с SHA-256 и ротация без потери блокировок | **accepted** (владелец 2026-12-02, В24-а, с уточнениями: обе версии на каждой попытке, вывод только задачей счётчиков, третья версия запрещена в БД); дополняет 0003, 0017, 0025, 0027 | — (A2, ревью #38) |
| [0031](0031-react-type-definitions.md) | Описания типов React (`@types/react`, `@types/react-dom`) — только для сборки UI | **accepted** (владелец 2026-12-04); дополняет 0022 | — (A2 шаг 6а) |

## Решения A0

Все решения, которых ждал A0, приняты 2026-11-29 (ADR-0011…0015).
Открыты: значение TTL (после измерений восстановления, ADR-0013) и лицензия
(до публикации кода, ADR-0004).

## Решения A2 (проекты)

ADR-0022…0027 — решения шага 0 [плана A2](../plan/a2-foundation.md), статус
`proposed`, кроме принятых ADR-0023, ADR-0025 и ADR-0027. Реализация шага начинается только после принятия его ADR и
ответов на его вопросы. ADR-0024 и ADR-0027 уточняют ADR-0014 и ADR-0003 —
те остаются принятыми и не помечаются `superseded`.

## Проекты фазы B

- [0030. Сервис агента и жизненный цикл Xray](0030-agent-service.md) — proposed (R12).
